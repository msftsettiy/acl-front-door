# frontend.py
from flask import Flask, jsonify, request
from redis import Redis
import requests

from azure.confidentialledger import (
    ConfidentialLedgerClient, 
    ConfidentialLedgerCertificateCredential
)

from azure.confidentialledger.certificate import (
    ConfidentialLedgerCertificateClient,
)

from azure.core.exceptions import HttpResponseError

import os
import uuid
import tempfile
import json
import time

app = Flask(__name__)

# Redis configuration
redis_host = os.getenv('REDIS_HOST', '127.0.0.1')
redis_port = int(os.getenv('REDIS_PORT', 6379))
startup_nodes = [{'host': redis_host, 'port': redis_port}]

# Rate limiting configuration
RATE_LIMIT_WINDOW_SECONDS = int(os.getenv('RATE_LIMIT_WINDOW_SECONDS', 60))
RATE_LIMIT_MAX_REQUESTS = int(os.getenv('RATE_LIMIT_MAX_REQUESTS', 100))

# Ledger configuration
LEDGER_DNS_SUFFIX = os.getenv('LEDGER_DNS_SUFFIX', 'confidential-ledger-staging.azure.com')
IDENTITY_URL = os.getenv('IDENTITY_URL', 'https://identity.confidential-ledger-staging.azure.com')

# Connect to Azure Confidential Ledger using certs (path configurable via CERT_BASE_PATH)
cert_base_path = os.getenv('CERT_BASE_PATH', '/app/certs')
admin_cert = open(os.path.join(cert_base_path, 'admin_cert.pem'), 'r').read()
admin_privk = open(os.path.join(cert_base_path, 'admin_privk.pem'), 'r').read()
USER_CERTIFICATE = f"{admin_cert}\n{admin_privk}"

# Cache ledger clients and TLS cert paths per ledger
_ledger_clients = {}
_ledger_tls_paths = {}

# Persist user certificate to a temp file once
with tempfile.NamedTemporaryFile("w", suffix=".pem", delete=False) as user_cert_file:
    user_cert_file.write(USER_CERTIFICATE)
    user_certificate_path = user_cert_file.name


def _cache_key(ledger_id: str, key: str) -> str:
    return f"{{ledger:{ledger_id}}}:{key}"


def _rate_limit(ledger_id: str):
    client_id = request.remote_addr or "unknown"
    window = int(time.time() // RATE_LIMIT_WINDOW_SECONDS)
    rate_key = f"ratelimit:{ledger_id}:{client_id}:{window}"
    count = rc.incr(rate_key)
    if count == 1:
        rc.expire(rate_key, RATE_LIMIT_WINDOW_SECONDS)
    if count > RATE_LIMIT_MAX_REQUESTS:
        return False, count
    return True, count


def _get_ledger_client(ledger_id: str) -> ConfidentialLedgerClient:
    if ledger_id in _ledger_clients:
        return _ledger_clients[ledger_id]

    ledger_url = f"https://{ledger_id}.{LEDGER_DNS_SUFFIX}"

    # Fetch service certificate from ledger /node/network (staging) to use as TLS root
    network_resp = requests.get(f"{ledger_url}/node/network", timeout=5, verify=False)
    network_resp.raise_for_status()
    service_cert = network_resp.json().get("service_certificate")
    if not service_cert:
        raise RuntimeError("Failed to retrieve service certificate from ledger")

    with tempfile.NamedTemporaryFile("w", suffix=".pem", delete=False) as cert_file:
        cert_file.write(service_cert)
        ledger_tls_path = cert_file.name
        _ledger_tls_paths[ledger_id] = ledger_tls_path

    client = ConfidentialLedgerClient(
        endpoint=ledger_url,
        credential=ConfidentialLedgerCertificateCredential(
            certificate_path=user_certificate_path,
        ),
        ledger_certificate_path=ledger_tls_path
    )

    _ledger_clients[ledger_id] = client
    return client


print(f'Connecting to redis using nodes: {startup_nodes} on port {redis_port}...')

# Initialize the Redis client (single instance)
rc = Redis(host=startup_nodes[0]['host'], port=startup_nodes[0]['port'], decode_responses=True, socket_connect_timeout=5, retry_on_timeout=True)

print('done.')

# CREATE: write to Redis first, then ledger, then update Redis with ledger transaction id
@app.route('/ledger/<ledger_id>/<collectionid>', methods=['POST'])
def create_cache(ledger_id, collectionid):
    allowed, count = _rate_limit(ledger_id)
    if not allowed:
        return jsonify({"message": "Rate limit exceeded"}), 429

    body = request.get_json(silent=True) or {}
    value = body.get('value')
    if value is None:
        return jsonify({"message": "Missing 'value' in request body"}), 400

    key = str(uuid.uuid1())
    cache_key = _cache_key(ledger_id, key)

    # Stage in Redis
    rc.set(cache_key, json.dumps({
        "status": "pending",
        "collection_id": collectionid,
        "value": value
    }))

    try:
        ledger_client = _get_ledger_client(ledger_id)
        print(f'Writing entry to ledger {ledger_id}: {value} in collection {collectionid}...')
        post_entry_result = ledger_client.create_ledger_entry(  # type: ignore[attr-defined]
            {"contents": f"{value}"},
            collection_id=collectionid
        )

        transaction_id = post_entry_result["transactionId"]
        rc.set(cache_key, json.dumps({
            "status": "committed",
            "transaction_id": transaction_id,
            "collection_id": collectionid,
            "value": value
        }))
        print(f'Committed to ledger {ledger_id} at Tx {transaction_id}; updated cache key {key}.')

        return jsonify({"message": key, "transaction_id": transaction_id}), 201
    except HttpResponseError as e:
        rc.set(cache_key, json.dumps({
            "status": "failed",
            "collection_id": collectionid,
            "value": value,
            "error": str(e)
        }))
        print("Request failed: {}".format(e.response.json()))  # type: ignore[union-attr]
        return jsonify({"message": "Ledger write failed"}), 502
    except Exception as e:  # broad catch to ensure cache reflects failure
        rc.set(cache_key, json.dumps({
            "status": "failed",
            "collection_id": collectionid,
            "value": value,
            "error": str(e)
        }))
        return jsonify({"message": "Unexpected error"}), 500


# READ: fetch namespaced key
@app.route('/ledger/<ledger_id>/<key>', methods=['GET'])
def get_cache(ledger_id, key):
    allowed, count = _rate_limit(ledger_id)
    if not allowed:
        return jsonify({"message": "Rate limit exceeded"}), 429

    cache_key = _cache_key(ledger_id, key)
    if rc.exists(cache_key):
        try:
            raw_value = rc.get(cache_key)
            try:
                parsed = json.loads(raw_value)
            except Exception:
                parsed = raw_value
            return jsonify({"key": key, "ledger_id": ledger_id, "value": parsed}), 200
        except HttpResponseError as e:
            print("Request failed: {}".format(e.response.json()))  # type: ignore[union-attr]
            return jsonify({"message": "Request failed"}), 500
    else:
        return jsonify({"message": "Key not found"}), 404

@app.route('/health_check', methods=['GET'])
def health_check():
    return jsonify({"status": "healthy"}), 200

if __name__ == '__main__':
    app.run(host='0.0.0.0', port=5000)