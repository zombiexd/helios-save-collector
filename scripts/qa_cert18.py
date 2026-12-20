"""Ephemeral test CA for local curl QA."""
from cryptography import x509
from cryptography.hazmat.primitives import hashes,serialization as ser
from cryptography.hazmat.primitives.asymmetric import rsa
from pathlib import Path
import datetime as dt, tempfile,threading,ssl,http.server,subprocess,time
def cert(label,issuer=None):
 key=rsa.generate_private_key(public_exponent=65537,key_size=2048)
 subject=x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME,label)])
 now=dt.datetime.now(dt.timezone.utc)
 b=x509.CertificateBuilder().subject_name(subject).issuer_name(issuer[0].subject if issuer else subject).public_key(key.public_key()).serial_number(x509.random_serial_number()).not_valid_before(now-dt.timedelta(minutes=5)).not_valid_after(now+dt.timedelta(hours=1)).add_extension(x509.BasicConstraints(ca=not issuer,path_length=None),True)
 if issuer:b=b.add_extension(x509.SubjectAlternativeName([x509.DNSName(label)]),False)
 return b.sign(issuer[1] if issuer else key,hashes.SHA256()),key
