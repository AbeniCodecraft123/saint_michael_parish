import base64
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

key = ec.generate_private_key(ec.SECP256R1())
private_raw = key.private_numbers().private_value.to_bytes(32, "big")
public_raw = key.public_key().public_bytes(
    serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
)

def b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()

print("VAPID_PRIVATE_KEY=" + b64(private_raw))
print("VAPID_PUBLIC_KEY=" + b64(public_raw))