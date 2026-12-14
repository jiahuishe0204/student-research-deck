"""Select citation metadata for downstream stages and delivery."""

from urllib.parse import parse_qsl, urlsplit


_FIELDS = (
    "source_id", "source", "source_type", "title", "journal", "year", "volume",
    "issue", "pages", "doi", "pmid", "pmcid", "canonical_identity",
    "independence_group", "access", "publication_level", "reading_scope", "retrieved_at",
)
_LIST_FIELDS = ("authors", "publication_types", "intended_uses", "also_found_in")
_PROVENANCE_FIELDS = ("source_id", "source", "access", "retrieved_at")
_MODEL_FIELDS = (
    "patent_id", "patent_number", "patent_family_id", "family_id", "publication_date",
    "application_date", "assignee", "authority", "trial_id", "nct_id", "registry_id",
    "retrieval_provider", "abstract",
)
_CREDENTIAL_QUERY_KEYS = {
    "access_token", "api_key", "apikey", "auth", "authorization", "credential",
    "key-pair-id", "password", "q-signature", "security_token", "sig", "signature", "token",
}


def _https_url(value):
    if not isinstance(value, str) or not value.startswith("https://") or any(c.isspace() for c in value):
        return False
    try:
        parsed = urlsplit(value)
        port = parsed.port
        query_keys = (key.casefold() for key, _ in parse_qsl(parsed.query, keep_blank_values=True))
        return bool(parsed.hostname) and parsed.username is None and (port is None or port > 0) and not any(
            key in _CREDENTIAL_QUERY_KEYS or key.startswith(("x-amz-", "x-goog-", "x-cos-"))
            for key in query_keys
        )
    except ValueError:
        return False


def _fields(source, keys):
    entry = {key: source[key] for key in keys if type(source.get(key)) in (str, int)}
    url = source.get("url")
    if _https_url(url):
        entry["url"] = url
    return entry


def citation_source(source):
    entry = _fields(source, _FIELDS)
    for key in _LIST_FIELDS:
        if isinstance(source.get(key), list):
            entry[key] = [item for item in source[key] if isinstance(item, str)]
    provenance = source.get("source_records")
    if isinstance(provenance, list):
        entry["source_records"] = [_fields(item, _PROVENANCE_FIELDS)
                                   for item in provenance if isinstance(item, dict)]
    return entry


def model_source(source):
    return {**citation_source(source), **_fields(source, _MODEL_FIELDS)}
