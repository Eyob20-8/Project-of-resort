"""Secure Chapa checkout and payment reconciliation for Kedamawi Resort.

The browser never decides whether a payment is successful. Every successful
payment is verified by this server against Chapa's v2 API before checkout is
finalized or a receipt is issued.
"""
from __future__ import annotations

import hmac
import json
import os
import uuid
import secrets
import urllib.error
import urllib.request
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from io import BytesIO
from contextlib import contextmanager
from xml.sax.saxutils import escape

from flask import (
    Blueprint, abort, current_app, flash, redirect, render_template,
    request, send_file, session, url_for
)


def create_payment_blueprint(get_db, login_required, admin_required, chapa_secret_key):
    bp = Blueprint("payments", __name__)
    api_base = os.getenv("CHAPA_API_BASE_URL", "https://api.chapa.global/v2").rstrip("/")
    @contextmanager
    def db_conn():
        conn = get_db()
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def csrf_token():
        token = session.get("_payment_csrf")
        if not token:
            token = secrets.token_urlsafe(32)
            session["_payment_csrf"] = token
        return token

    def valid_csrf():
        supplied = request.form.get("csrf_token", "")
        expected = session.get("_payment_csrf", "")
        return bool(supplied and expected and hmac.compare_digest(supplied, expected))

    def init_payment_table():
        with db_conn() as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS payments (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    booking_id INTEGER NOT NULL,
                    merchant_reference TEXT NOT NULL UNIQUE,
                    provider_reference TEXT,
                    amount_cents INTEGER NOT NULL,
                    currency TEXT NOT NULL DEFAULT 'ETB',
                    status TEXT NOT NULL DEFAULT 'PENDING',
                    checkout_url TEXT,
                    guest_name TEXT NOT NULL,
                    email TEXT NOT NULL,
                    room_number INTEGER NOT NULL,
                    room_type TEXT NOT NULL,
                    checkin TEXT NOT NULL,
                    checkout TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    verified_at TEXT,
                    evidence_filename TEXT,
                    admin_note TEXT,
                    reviewed_at TEXT,
                    reviewed_by INTEGER
                )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_payments_user ON payments(user_id)")
            existing = {row["name"] for row in conn.execute("PRAGMA table_info(payments)")}
            for name, declaration in (
                ("evidence_filename", "TEXT"),
                ("admin_note", "TEXT"),
                ("reviewed_at", "TEXT"),
                ("reviewed_by", "INTEGER"),
            ):
                if name not in existing:
                    conn.execute("ALTER TABLE payments ADD COLUMN " + name + " " + declaration)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_payments_status ON payments(status)")

    init_payment_table()

    def api_request(path, method="GET", payload=None, idempotency_key=None):
        if not chapa_secret_key:
            raise RuntimeError("CHAPA_SECRET_KEY is not configured on the server.")
        headers = {
            "Authorization": f"Bearer {chapa_secret_key}",
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        body = json.dumps(payload).encode("utf-8") if payload is not None else None
        req = urllib.request.Request(
            f"{api_base}{path}", data=body, headers=headers, method=method
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            current_app.logger.error("Chapa API returned HTTP %s: %s", exc.code, detail[:500])
            raise RuntimeError("The payment provider could not process this request.") from exc
        except (urllib.error.URLError, TimeoutError) as exc:
            current_app.logger.exception("Chapa API connection failed")
            raise RuntimeError("Could not connect to the payment provider. Please retry.") from exc

    def booking_amount(booking):
        start = date.fromisoformat(booking["checkin"])
        end = date.fromisoformat(booking["checkout"])
        nights = (end - start).days
        if nights < 1:
            raise ValueError("The booking checkout date must be after its check-in date.")
        total = Decimal(str(booking["price"])) * nights
        cents = int((total * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
        return nights, cents

    def verify_with_provider(payment):
        reference = payment["merchant_reference"]
        result = api_request(f"/payments/{reference}/verify")
        data = result.get("data") or {}
        status = str(data.get("status", "")).upper()
        returned_reference = data.get("merchant_reference")
        returned_amount = data.get("amount")
        returned_currency = str(data.get("currency", "")).upper()

        try:
            amount_matches = int(Decimal(str(returned_amount))) == int(payment["amount_cents"])
        except Exception:
            amount_matches = False

        if (
            status != "SUCCESS"
            or not amount_matches
            or returned_currency != payment["currency"]
            or returned_reference != reference
        ):
            with db_conn() as conn:
                conn.execute(
                    "UPDATE payments SET status = ? WHERE id = ? AND status NOT IN ('APPROVED','PAID')",
                    ("VERIFICATION_FAILED" if status == "SUCCESS" else (status.upper() or "PENDING"), payment["id"]),
                )
            return False

        with db_conn() as conn:
            current = conn.execute("SELECT * FROM payments WHERE id = ?", (payment["id"],)).fetchone()
            if not current:
                return False
            if current["status"] not in ("APPROVED", "PAID"):
                conn.execute("""
                    UPDATE payments SET status = 'PROVIDER_VERIFIED',
                        provider_reference = ?, verified_at = CURRENT_TIMESTAMP
                    WHERE id = ? AND status NOT IN ('APPROVED', 'PAID')
                """, (data.get("chapa_reference") or data.get("processor_reference"), payment["id"]))
        # Provider verification is separate from admin approval.
        return True

    @bp.get("/checkout")
    @login_required
    def checkout_page():
        with db_conn() as conn:
            bookings = conn.execute("""
                SELECT b.rowid AS id, b.fullname, b.email, b.Room_number,
                       b.Room_type, b.checkin, b.checkout, r.price
                FROM bookings b JOIN Room r ON r.Room_No = b.Room_number
                WHERE lower(b.email) = lower(?)
                ORDER BY b.rowid DESC
            """, (session.get("email", ""),)).fetchall()
            recent = conn.execute(
                "SELECT * FROM payments WHERE user_id = ? ORDER BY id DESC LIMIT 10",
                (session["user_id"],)
            ).fetchall()
        items = []
        for booking in bookings:
            try:
                nights, cents = booking_amount(booking)
                items.append({**dict(booking), "nights": nights, "amount_cents": cents})
            except (ValueError, TypeError):
                current_app.logger.warning("Skipping invalid booking %s", booking["id"])
        return render_template(
            "checkout.html", bookings=items, recent_payments=recent,
            csrf_token=csrf_token()
        )

    @bp.post("/checkout/pay")
    @login_required
    def start_payment():
        if not valid_csrf():
            abort(400, description="Invalid form token. Refresh the page and try again.")
        booking_id = request.form.get("booking_id", type=int)
        if not booking_id:
            flash("Choose a valid active booking.", "error")
            return redirect(url_for("payments.checkout_page"))

        with db_conn() as conn:
            booking = conn.execute("""
                SELECT b.rowid AS id, b.fullname, b.email, b.Room_number,
                       b.Room_type, b.checkin, b.checkout, r.price
                FROM bookings b JOIN Room r ON r.Room_No = b.Room_number
                WHERE b.rowid = ? AND lower(b.email) = lower(?)
            """, (booking_id, session.get("email", ""))).fetchone()

        if not booking:
            flash("That booking does not belong to your account or is no longer active.", "error")
            return redirect(url_for("payments.checkout_page"))

        try:
            nights, amount_cents = booking_amount(booking)
        except (ValueError, TypeError):
            flash("The booking dates are invalid. Please contact the resort.", "error")
            return redirect(url_for("payments.checkout_page"))

        if amount_cents < 100:
            flash("The amount is below the provider's minimum payment amount.", "error")
            return redirect(url_for("payments.checkout_page"))

        merchant_reference = "KD" + secrets.token_hex(8).upper()
        with db_conn() as conn:
            cursor = conn.execute("""
                INSERT INTO payments (
                    user_id, booking_id, merchant_reference, amount_cents, currency,
                    status, guest_name, email, room_number, room_type, checkin, checkout
                ) VALUES (?, ?, ?, ?, 'ETB', 'INITIATING', ?, ?, ?, ?, ?, ?)
            """, (
                session["user_id"], booking["id"], merchant_reference, amount_cents,
                booking["fullname"], booking["email"], booking["Room_number"],
                booking["Room_type"], booking["checkin"], booking["checkout"]
            ))
            payment_id = cursor.lastrowid

        name_parts = booking["fullname"].strip().split(maxsplit=1)
        payload = {
            "amount": amount_cents,
            "currency": "ETB",
            "merchant_reference": merchant_reference,
            "customer": {
                "first_name": name_parts[0] if name_parts else "Guest",
                "last_name": name_parts[1] if len(name_parts) > 1 else "Resort",
                "email": booking["email"],
            },
            "callback_url": url_for("payments.payment_callback", _external=True),
            "return_url": url_for("payments.payment_return", _external=True, merchant_reference=merchant_reference),
            "meta": {"booking_id": booking["id"], "guest_id": session["user_id"]},
            "customization": {
                "title": "Kedamawi Resort",
                "description": f"Room {booking['Room_number']} - {nights} night(s)",
            },
        }

        try:
            response = api_request(
                "/payments/hosted", method="POST", payload=payload,
                idempotency_key=secrets.token_urlsafe(24)
            )
            data = response.get("data") or {}
            checkout_url = data.get("checkout_url")
            if str(response.get("status", "")).lower() != "success" or not checkout_url:
                raise RuntimeError("The payment provider did not return a checkout link.")
            with db_conn() as conn:
                conn.execute(
                    "UPDATE payments SET status = 'PENDING', checkout_url = ? WHERE id = ?",
                    (checkout_url, payment_id),
                )
            return redirect(checkout_url)
        except Exception as exc:
            current_app.logger.exception("Could not initialize payment")
            with db_conn() as conn:
                conn.execute("UPDATE payments SET status = 'INITIATION_FAILED' WHERE id = ?", (payment_id,))
            flash(str(exc), "error")
            return redirect(url_for("payments.checkout_page"))

    @bp.route("/payments/callback", methods=["GET", "POST"])
    def payment_callback():
        # Treat callback data only as a reference; always verify with Chapa.
        payload = request.get_json(silent=True) or request.form.to_dict() or request.args.to_dict()
        reference = payload.get("trx_ref") or payload.get("tx_ref") or payload.get("merchant_reference")
        if not reference:
            return {"status": "ignored", "message": "Missing transaction reference"}, 400
        with db_conn() as conn:
            payment = conn.execute(
                "SELECT * FROM payments WHERE merchant_reference = ?", (reference,)
            ).fetchone()
        if not payment:
            return {"status": "ignored"}, 404
        try:
            verified = verify_with_provider(payment)
            return {"status": "verified" if verified else "not_verified"}, 200
        except Exception:
            current_app.logger.exception("Chapa callback verification failed")
            return {"status": "verification_error"}, 503

    @bp.get("/payments/return")
    @login_required
    def payment_return():
        reference = request.args.get("merchant_reference", "")
        with db_conn() as conn:
            payment = conn.execute("""
                SELECT * FROM payments WHERE merchant_reference = ? AND user_id = ?
            """, (reference, session["user_id"])).fetchone()
        if not payment:
            abort(404)
        try:
            paid = verify_with_provider(payment)
        except Exception:
            current_app.logger.exception("Payment return verification failed")
            paid = False
        flash(
            "Chapa verified your payment. Submit the PDF confirmation and wait for admin approval."
            if paid else "Payment is not confirmed yet. You can retry or contact the resort.",
            "success" if paid else "error"
        )
        return redirect(url_for("payments.checkout_page"))

    @bp.get("/payments/<int:payment_id>/receipt")
    @login_required
    def download_receipt(payment_id):
        with db_conn() as conn:
            payment = conn.execute("SELECT * FROM payments WHERE id = ?", (payment_id,)).fetchone()
        if not payment:
            abort(404)
        if session.get("role") != "admin" and payment["user_id"] != session["user_id"]:
            abort(403)
        if payment["status"] not in ("APPROVED", "PAID"):
            abort(409, description="A receipt is available only after server-side payment verification.")
        from reportlab.lib.pagesizes import A4
        from reportlab.lib.styles import getSampleStyleSheet
        from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle
        from reportlab.lib import colors
        from reportlab.lib.units import mm

        buffer = BytesIO()
        doc = SimpleDocTemplate(buffer, pagesize=A4, rightMargin=22*mm, leftMargin=22*mm)
        styles = getSampleStyleSheet()
        story = [
            Paragraph("KEDAMAWI RESORT", styles["Title"]),
            Paragraph("Verified Payment Receipt", styles["Heading2"]),
            Spacer(1, 8*mm),
        ]
        rows = [
            ["Payment reference", escape(payment["merchant_reference"])],
            ["Provider reference", escape(payment["provider_reference"] or "Not supplied")],
            ["Guest", escape(payment["guest_name"])],
            ["Email", escape(payment["email"])],
            ["Room", f"{payment['room_number']} - {escape(payment['room_type'])}"],
            ["Stay", f"{escape(payment['checkin'])} to {escape(payment['checkout'])}"],
            ["Amount paid", f"{Decimal(payment['amount_cents']) / 100:,.2f} {payment['currency']}"],
            ["Payment status", "APPROVED - VERIFIED WITH CHAPA AND ADMIN"],
            ["Verified at", escape(payment["verified_at"] or "")],
        ]
        table = Table(rows, colWidths=[48*mm, 105*mm])
        table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (0, -1), colors.whitesmoke),
            ("GRID", (0, 0), (-1, -1), 0.4, colors.lightgrey),
            ("PADDING", (0, 0), (-1, -1), 8),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ]))
        story.extend([table, Spacer(1, 10*mm),
                      Paragraph("This receipt was generated by Kedamawi Resort after server-side verification with the payment provider. It is not a payment credential.", styles["BodyText"])])
        doc.build(story)
        buffer.seek(0)
        return send_file(
            buffer, mimetype="application/pdf", as_attachment=True,
            download_name=f"Kedamawi-receipt-{payment['merchant_reference']}.pdf"
        )

    @bp.get("/admin/payments")
    @admin_required
    def admin_dashboard():
        with db_conn() as conn:
            payments = conn.execute("""
                SELECT p.*, u.username AS account_username FROM payments p LEFT JOIN users u ON u.id = p.user_id ORDER BY p.id DESC LIMIT 200
            """).fetchall()
        return render_template(
            "admin_payments.html", payments=payments, csrf_token=csrf_token()
        )

    @bp.post("/admin/payments/verify")
    @admin_required
    def admin_verify():
        if not valid_csrf():
            abort(400, description="Invalid form token. Refresh the page and try again.")
        reference = request.form.get("merchant_reference", "").strip()
        with db_conn() as conn:
            payment = conn.execute(
                "SELECT * FROM payments WHERE merchant_reference = ?", (reference,)
            ).fetchone()
        if not payment:
            flash("No payment attempt matches that merchant reference.", "error")
            return redirect(url_for("payments.admin_dashboard"))
        try:
            paid = verify_with_provider(payment)
            flash(
                "Chapa verified the transaction. The admin must review the PDF and approve checkout."
                if paid else "Provider verification did not confirm a matching successful payment.",
                "success" if paid else "error"
            )
        except Exception:
            current_app.logger.exception("Admin payment verification failed")
            flash("Could not verify this payment with Chapa. Try again later.", "error")
        return redirect(url_for("payments.admin_dashboard"))


    @bp.post("/payments/<int:payment_id>/evidence")
    @login_required
    def submit_evidence(payment_id):
        if not valid_csrf():
            abort(400, description="Invalid form token.")
        upload = request.files.get("evidence")
        if not upload or not upload.filename or not upload.filename.lower().endswith(".pdf"):
            abort(400, description="Choose a PDF transaction receipt.")
        upload.stream.seek(0, os.SEEK_END)
        size = upload.stream.tell()
        upload.stream.seek(0)
        if size < 8 or size > 5 * 1024 * 1024 or upload.stream.read(5) != b"%PDF-":
            abort(400, description="Upload a valid PDF no larger than 5 MB.")
        upload.stream.seek(0)
        with db_conn() as conn:
            payment = conn.execute("SELECT * FROM payments WHERE id = ? AND user_id = ?", (payment_id, session["user_id"])).fetchone()
            if not payment:
                abort(404)
            if payment["status"] in ("APPROVED", "PAID"):
                abort(409, description="This payment has already been approved.")
            evidence_dir = os.path.join(current_app.instance_path, "payment_evidence")
            os.makedirs(evidence_dir, mode=0o700, exist_ok=True)
            filename = uuid.uuid4().hex + ".pdf"
            upload.save(os.path.join(evidence_dir, filename))
            conn.execute("UPDATE payments SET evidence_filename = ?, status = CASE WHEN status = 'PROVIDER_VERIFIED' THEN status ELSE 'AWAITING_ADMIN' END, admin_note = NULL, reviewed_at = NULL, reviewed_by = NULL WHERE id = ?", (filename, payment_id))
        flash("Your PDF was submitted. Checkout is waiting for admin review.", "success")
        return redirect(url_for("payments.checkout_page"))

    @bp.get("/admin/payments/evidence/<int:payment_id>")
    @admin_required
    def admin_evidence(payment_id):
        from flask import send_from_directory
        with db_conn() as conn:
            payment = conn.execute("SELECT evidence_filename FROM payments WHERE id = ?", (payment_id,)).fetchone()
        if not payment or not payment["evidence_filename"]:
            abort(404)
        return send_from_directory(os.path.join(current_app.instance_path, "payment_evidence"), payment["evidence_filename"], mimetype="application/pdf", as_attachment=True)

    @bp.post("/admin/payments/approve")
    @admin_required
    def admin_approve():
        if not valid_csrf():
            abort(400)
        payment_id = request.form.get("payment_id", type=int)
        note = request.form.get("admin_note", "").strip()[:500]
        with db_conn() as conn:
            payment = conn.execute("SELECT * FROM payments WHERE id = ?", (payment_id,)).fetchone()
            if not payment:
                abort(404)
            if payment["status"] != "PROVIDER_VERIFIED" or not payment["evidence_filename"]:
                flash("Approval blocked: upload PDF evidence and verify the transaction first.", "error")
                return redirect(url_for("payments.admin_dashboard"))
            booking = conn.execute("SELECT rowid AS id FROM bookings WHERE rowid = ? AND email = ? AND Room_number = ?", (payment["booking_id"], payment["email"], payment["room_number"])).fetchone()
            if not booking:
                flash("Original booking not found. Checkout was not changed.", "error")
                return redirect(url_for("payments.admin_dashboard"))
            conn.execute("INSERT INTO Records (USER_ID, fullname, email, room_number, room_type) VALUES (?, ?, ?, ?, ?)", (payment["user_id"], payment["guest_name"], payment["email"], payment["room_number"], payment["room_type"]))
            conn.execute("DELETE FROM bookings WHERE rowid = ?", (payment["booking_id"],))
            conn.execute("UPDATE Room SET status = 'available' WHERE Room_No = ?", (payment["room_number"],))
            conn.execute("UPDATE payments SET status = 'APPROVED', admin_note = ?, reviewed_at = CURRENT_TIMESTAMP, reviewed_by = ? WHERE id = ?", (note, session["user_id"], payment_id))
        flash("Payment approved. Checkout is finalized.", "success")
        return redirect(url_for("payments.admin_dashboard"))

    @bp.post("/admin/payments/reject")
    @admin_required
    def admin_reject():
        if not valid_csrf():
            abort(400)
        payment_id = request.form.get("payment_id", type=int)
        note = request.form.get("admin_note", "").strip()[:500]
        if not note:
            flash("Enter a reason before rejecting a payment.", "error")
            return redirect(url_for("payments.admin_dashboard"))
        with db_conn() as conn:
            payment = conn.execute("SELECT * FROM payments WHERE id = ?", (payment_id,)).fetchone()
            if not payment:
                abort(404)
            if payment["status"] in ("APPROVED", "PAID"):
                abort(409)
            conn.execute("UPDATE payments SET status = 'REJECTED', admin_note = ?, reviewed_at = CURRENT_TIMESTAMP, reviewed_by = ? WHERE id = ?", (note, session["user_id"], payment_id))
        flash("Payment rejected. The user can review the reason.", "success")
        return redirect(url_for("payments.admin_dashboard"))

    return bp
