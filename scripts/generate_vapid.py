"""Make the key that turns on leave alerts.

    python scripts/generate_vapid.py

Set the printed value as VAPID_PRIVATE_KEY on Render. Keep it secret, and keep
it the same: a new key means every device has to turn alerts on again.
"""
import base64

from cryptography.hazmat.primitives.asymmetric import ec

key = ec.generate_private_key(ec.SECP256R1()).private_numbers().private_value
print("VAPID_PRIVATE_KEY=" + base64.urlsafe_b64encode(key.to_bytes(32, "big")).rstrip(b"=").decode())
