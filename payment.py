import os

from flask import render_template


def bank_details():
    return {
        "bank": os.getenv("BANK_NAME", "Moniepoint MFB"),
        "account_name": os.getenv("BANK_ACCOUNT_NAME", "GLOBAL BLESSED CRUSADER ORGANIZATION SAINT"
                                                       "MICHAEL PARISH"),
        "account_number": os.getenv("BANK_ACCOUNT_NUMBER", "4669865704"),
    }


def give():
    return render_template("give.html", title="Give", bank=bank_details())


def register_payment_routes(app, csrf=None):
    app.add_url_rule("/give", endpoint="give", view_func=give, methods=["GET"])