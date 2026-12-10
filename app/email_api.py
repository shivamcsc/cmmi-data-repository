"""
Sends transactional email through CSC's internal Email API
(https://msg.csccloud.in/gate/email), per CSC e-Governance's "Email API
Integration Document" v1.2 (Java version, section 5): the message fields
are JSON-encoded, AES-256-CBC encrypted with a random 16-byte IV prepended
to the ciphertext, the whole thing base64-encoded, and posted as
{"reqData": "<that>", "clientId": "..."}.

clientId, templateId and the production AES key are issued per application
by the CSC tech team -- set EMAIL_API_CLIENT_ID / EMAIL_API_TEMPLATE_ID /
EMAIL_API_KEY in .env once they are. Until then, send_email raises
EmailSendError and callers fall back to showing the password on screen only.
"""
import base64
import json
import os
import time
import urllib.error
import urllib.request

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from app import config


class EmailSendError(Exception):
    """The Email API is not configured, could not be reached, or refused the request."""


def _pkcs7_pad(data: bytes, block_size: int = 16) -> bytes:
    pad_len = block_size - (len(data) % block_size)
    return data + bytes([pad_len]) * pad_len


def _encrypt(payload: dict) -> str:
    key = base64.b64decode(config.EMAIL_API_KEY)
    iv = os.urandom(16)
    data = _pkcs7_pad(json.dumps(payload).encode("utf-8"))
    cipher = Cipher(algorithms.AES(key), modes.CBC(iv))
    encryptor = cipher.encryptor()
    cipher_text = encryptor.update(data) + encryptor.finalize()
    return base64.b64encode(iv + cipher_text).decode("ascii")


def send_email(to_email, subject, html_body, msg_data=None):
    """
    Send one email. Raises EmailSendError on any failure -- callers should
    catch it and carry on (an account still has its password shown on
    screen regardless of whether the email went out).
    """
    if not (config.EMAIL_API_KEY and config.EMAIL_API_CLIENT_ID and config.EMAIL_API_TEMPLATE_ID):
        raise EmailSendError(
            "Email API is not configured -- set EMAIL_API_CLIENT_ID, EMAIL_API_KEY "
            "and EMAIL_API_TEMPLATE_ID in .env (issued by the CSC tech team)."
        )
    if not to_email:
        raise EmailSendError("This account has no email address on file.")

    payload = {
        "ccmail": "na",
        "fileName": "na",
        "clientId": config.EMAIL_API_CLIENT_ID,
        "fileData": "na",
        "msgBody": base64.b64encode(html_body.encode("utf-8")).decode("ascii"),
        "templateId": config.EMAIL_API_TEMPLATE_ID,
        "reqAction": "EMAIL",
        "msgSubject": subject,
        "sender": config.EMAIL_SENDER_NAME,
        "fileMime": "na",
        "msgData": msg_data or subject,
        "refId": "%d" % int(time.time() * 1000),
        "msgCategory": "GENERAL",
        "email": to_email,
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    body = json.dumps({
        "reqData": _encrypt(payload),
        "clientId": config.EMAIL_API_CLIENT_ID,
    }).encode("utf-8")

    request = urllib.request.Request(
        config.EMAIL_API_URL, data=body, method="POST",
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=config.EMAIL_API_TIMEOUT) as response:
            result = json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, ValueError) as exc:
        raise EmailSendError("Could not reach the Email API: %s" % exc) from exc

    if result.get("resCode") != "000":
        raise EmailSendError("Email API refused the request: %s" % result.get("resMsg"))
    return result


def credentials_email(full_name, username, password, reset=False):
    """The subject/body pair for handing someone their sign-in."""
    subject = "Your Central Data Repository password has been reset" if reset else \
        "Your Central Data Repository sign-in"
    body = (
        "<p>Dear %s,</p>"
        "<p>%s for the Central Data Collection Repository:</p>"
        "<p><strong>Login id:</strong> %s<br>"
        "<strong>Password:</strong> %s</p>"
        "<p>You will be asked to change this password the first time you sign in. "
        "Please do not share it.</p>"
        "<p>Regards,<br>Central Data Repository</p>"
    ) % (
        full_name,
        "Here is your reset password" if reset else "Here is your sign-in",
        username, password,
    )
    return subject, body
