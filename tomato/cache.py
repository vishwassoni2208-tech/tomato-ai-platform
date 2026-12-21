import hashlib
import json
import math
import re
import time
import uuid

from .config import CACHE_SIMILARITY_THRESHOLD, CACHE_TTL_SECONDS
from .db import connect, transaction


def embed(text, dimensions=384):
    """Small deterministic character/token embedding; no external service on the hot path."""
    normalized = re.sub(r"\s+", " ", text.lower()).strip()
    features = re.findall(r"[\w₹]+", normalized)
    features.extend(normalized[i:i + 3] for i in range(max(0, len(normalized) - 2)))
    vector = [0.0] * dimensions
    for feature in features:
        digest = hashlib.blake2b(feature.encode("utf-8"), digest_size=8).digest()
        index = int.from_bytes(digest[:4], "big") % dimensions
        vector[index] += 1.0 if digest[4] % 2 else -1.0
    norm = math.sqrt(sum(x * x for x in vector)) or 1.0
    return [x / norm for x in vector]


def cosine(a, b):
    return sum(x * y for x, y in zip(a, b))


def lookup(team_id, query, model):
    vector = embed(query)
    now = time.time()
    conn = connect()
    conn.execute("DELETE FROM cache WHERE expires_at < ?", (now,))
    rows = conn.execute("SELECT vector,query,response FROM cache WHERE team_id=? AND model=? AND expires_at>=?", (team_id, model, now)).fetchall()
    conn.close()
    def safety_signature(text):
        lower = text.lower()
        numbers = re.findall(r"\b\d+\b", lower)
        negation = sorted(set(re.findall(r"\b(?:not|no|never|without|except|cannot|can't|won't|isn't|aren't)\b", lower)))
        intent = sorted(set(re.findall(r"\b(?:refund|return|cancel|replace|exchange|chargeback|eligible|ineligible)\b", lower)))
        return numbers, negation, intent
    incoming_safety = safety_signature(query)
    best = None
    for row in rows:
        if row["query"] and safety_signature(row["query"]) != incoming_safety:
            continue
        score = cosine(vector, json.loads(row["vector"]))
        if score >= CACHE_SIMILARITY_THRESHOLD and (best is None or score > best[0]):
            best = (score, json.loads(row["response"]))
    return best[1] if best else None


def store(team_id, query, response, model):
    now = time.time()
    with transaction() as conn:
        conn.execute("INSERT INTO cache(id,team_id,fingerprint,vector,query,response,model,expires_at,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                     (str(uuid.uuid4()), team_id, hashlib.sha256(query.encode()).hexdigest(), json.dumps(embed(query)), query,
                      json.dumps(response), model, now + CACHE_TTL_SECONDS, now))
