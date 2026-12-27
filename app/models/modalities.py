"""Check the exact verified release against the current deployment allowlist."""

from hashlib import sha256

from app.models.network import targets


def supports_images(db, scope_id: int, resource_id: int, version: int) -> bool:
    approved = {
        sha256(f"{target.id}\x1f{target.base}\x1f{model}".encode()).digest()
        for target in targets().values()
        for model in target.image_models
    }
    if not approved:
        return False
    (fingerprint,) = db.execute(
        "SELECT bound_image_target(%s,%s,%s)", (int(scope_id), int(resource_id), version)
    ).fetchone()
    return fingerprint in approved
