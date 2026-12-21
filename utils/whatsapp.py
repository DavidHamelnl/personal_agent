"""
PersonalAgent - WhatsApp Cloud API send module (step 1)

What this file does:
    - Sends text messages via the WhatsApp Cloud API using your Meta test number
    - Safe to run locally from your Mac (no server needed for SENDING)
    - Receiving replies (webhook) comes later, on the server (step 3/4)

Setup (one time):
    1. Put this file somewhere in your project, e.g.  ~/dev/personal-agent/whatsapp.py
    2. In that same folder, create a file named ".env" with EXACTLY these three lines
       (fill in your own values, no quotes, no spaces around =):

           WHATSAPP_TOKEN=your-permanent-system-user-token
           WHATSAPP_PHONE_NUMBER_ID=your-phone-number-id-from-the-api-setup-page
           MY_PHONE=31612345678

       Notes:
       - WHATSAPP_TOKEN  : the permanent token you generated via the system user
                           (Business Settings -> System users). NOT the 24h temporary one.
       - PHONE_NUMBER_ID : from the API Setup page in your Meta app ("Phone number ID")
       - MY_PHONE        : your own mobile number in international format,
                           digits only, no + and no leading 00 (e.g. 31612345678)

    3. Install dependencies and run:

           uv add requests python-dotenv
           uv run whatsapp.py

Expected result: a WhatsApp message from your test number arrives on your phone.
"""

import os
import sys

import requests
from dotenv import load_dotenv

load_dotenv()

# Credentials come from .env - never hardcode tokens in this file
WHATSAPP_TOKEN = os.environ["WHATSAPP_TOKEN"]
PHONE_NUMBER_ID = os.environ["WHATSAPP_PHONE_NUMBER_ID"]

API_URL = f"https://graph.facebook.com/v21.0/{PHONE_NUMBER_ID}/messages"
HEADERS = {
    "Authorization": f"Bearer {WHATSAPP_TOKEN}",
    "Content-Type": "application/json",
}


def send_text(to: str, body: str) -> dict:
    """Send a plain text WhatsApp message. Returns Meta's JSON response.

    `to` = recipient number, international, digits only (e.g. "31612345678").
    Raises requests.HTTPError (with Meta's error message) if the API rejects it.
    """
    payload = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": to,
        "type": "text",
        "text": {"preview_url": False, "body": body},
    }
    response = requests.post(API_URL, headers=HEADERS, json=payload, timeout=30)
    if response.status_code >= 400:
        # Meta puts the real cause in the response body; show it instead of a bare 400.
        print("WhatsApp API error:", response.status_code)
        print(response.text)
        raise SystemExit(1)
    return response.json()


if __name__ == "__main__":
    # Quick local test: sends one message to your own phone.
    my_phone = os.environ.get("MY_PHONE")
    if not my_phone:
        sys.exit("MY_PHONE is not set in your .env file")

    print("Sending test message...")
    result = send_text(my_phone, "Hello from PersonalAgent! Step 1 works.")
    print("Meta response:", result)
    print("Done. Check your WhatsApp.")