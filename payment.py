import hmac
import hashlib
import logging
import os
import uuid
from decimal import Decimal

import requests
from flask import request, flash, redirect, url_for, render_template

from church_database import db, Donation, DonationForm, ActivityLog

logger = logging.getLogger(__name__)

PAYSTACK_BASE_URL = "https://api.paystack.co"
MIN_AMOUNT_NAIRA = Decimal("100")


def _secret_key():
    return os.getenv("PAYSTACK_SECRET_KEY", "")


def _headers():
    return {
        "Authorization": f"Bearer {_secret_key()}",
        "Content-Type": "application/json",
    }


def kobo_for(amount):
    return int((Decimal(str(amount)) * 100).to_integral_value())


def verify_signature(raw_body, received_signature):
    expected = hmac.new(
        _secret_key().encode("utf-8"),
        raw_body,
        hashlib.sha512
    ).hexdigest()
    return hmac.compare_digest(expected, received_signature or "")


def fetch_transaction(reference):
    response = requests.get(
        f"{PAYSTACK_BASE_URL}/transaction/verify/{reference}",
        headers=_headers(),
        timeout=30,
    )
    result = response.json()
    if not result.get("status"):
        return None
    return result.get("data")


def apply_result(donation, data):
    if donation.status == "successful":
        return True

    amount_ok = int(data.get("amount") or 0) == kobo_for(donation.amount)

    if data.get("status") == "success" and data.get("currency") == "NGN" and amount_ok:
        donation.status = "successful"
        donation.opay_transaction_id = str(data.get("id"))
        donation.payment_method = data.get("channel")
        donation.payment_response = data
        db.session.commit()
        ActivityLog.log(f"Donation received — ₦{donation.amount} ({donation.donation_type})")
        return True

    if data.get("status") == "success" and not amount_ok:
        logger.warning("Paystack amount mismatch for %s", donation.reference)

    if data.get("status") == "failed":
        donation.status = "failed"
        donation.payment_response = data
        db.session.commit()

    return False


def give():
    form = DonationForm()

    if form.validate_on_submit():
        amount = Decimal(str(form.amount.data))
        if amount < MIN_AMOUNT_NAIRA:
            flash("The minimum giving amount is ₦100.", "error")
            return redirect(url_for("give"))

        reference = f"DON-{uuid.uuid4().hex[:20].upper()}"

        donation = Donation(
            full_name=form.full_name.data,
            email=form.email.data,
            phone=form.phone.data,
            donation_type=form.donation_type.data,
            amount=amount,
            status="pending",
            reference=reference,
        )
        db.session.add(donation)
        db.session.commit()

        payload = {
            "email": form.email.data,
            "amount": kobo_for(amount),
            "currency": "NGN",
            "reference": reference,
            "callback_url": url_for("paystack_callback", _external=True),
            "metadata": {
                "full_name": form.full_name.data,
                "phone": form.phone.data,
                "donation_type": form.donation_type.data,
            },
        }

        try:
            response = requests.post(
                f"{PAYSTACK_BASE_URL}/transaction/initialize",
                headers=_headers(),
                json=payload,
                timeout=30,
            )
            result = response.json()
        except (requests.RequestException, ValueError):
            logger.exception("Paystack initialize failed")
            flash("Unable to connect to Paystack. Please try again.", "error")
            return redirect(url_for("give"))

        if not result.get("status"):
            flash(result.get("message", "Unable to start payment."), "error")
            return redirect(url_for("give"))

        data = result["data"]
        donation.opay_order_no = data.get("access_code")
        db.session.commit()

        ActivityLog.log(f"Giving initiated — ₦{amount} ({form.donation_type.data})")
        return redirect(data["authorization_url"])

    return render_template("give.html", title="Give", form=form)


def paystack_callback():
    reference = request.args.get("reference") or request.args.get("trxref")
    donation = Donation.query.filter_by(reference=reference).first() if reference else None

    if not donation:
        flash("We could not find that donation.", "error")
        return redirect(url_for("give"))

    try:
        data = fetch_transaction(reference)
    except (requests.RequestException, ValueError):
        logger.exception("Paystack verify failed for %s", reference)
        flash("We could not confirm your payment yet. Please check again shortly.", "error")
        return redirect(url_for("donation_summary", reference=reference))

    if data:
        apply_result(donation, data)

    return redirect(url_for("donation_summary", reference=reference))


def paystack_webhook():
    raw_body = request.get_data()
    if not verify_signature(raw_body, request.headers.get("x-paystack-signature")):
        logger.warning("Paystack webhook: invalid signature")
        return "", 400

    event = request.get_json(silent=True) or {}
    if event.get("event") == "charge.success":
        reference = (event.get("data") or {}).get("reference")
        donation = Donation.query.filter_by(reference=reference).first() if reference else None
        if donation:
            try:
                data = fetch_transaction(reference)
            except (requests.RequestException, ValueError):
                logger.exception("Paystack verify failed in webhook for %s", reference)
                return "", 500
            if data:
                apply_result(donation, data)

    return "", 200


def donation_success():
    return render_template("donation_success.html")


def donation_summary(reference):
    donation = Donation.query.filter_by(reference=reference).first_or_404()
    return render_template("donation_summary.html", donation=donation)


def register_payment_routes(app, csrf):
    app.add_url_rule("/give", endpoint="give", view_func=give, methods=["GET", "POST"])
    app.add_url_rule("/paystack/callback", endpoint="paystack_callback", view_func=paystack_callback)
    app.add_url_rule(
        "/paystack/webhook",
        endpoint="paystack_webhook",
        view_func=csrf.exempt(paystack_webhook),
        methods=["POST"],
    )
    app.add_url_rule("/donation/success", endpoint="donation_success", view_func=donation_success)
    app.add_url_rule("/donation/<reference>", endpoint="donation_summary", view_func=donation_summary)