"""Connection checks for configured PMS integrations."""
from fastapi import APIRouter, Depends, HTTPException

from accounts.api_dependencies import require_user
from pms.providers.pms_adapters import ADAPTERS, capabilities
from pms.snapshots.pms_cache import cache
from pms.pms_config import authorized_property, properties

router = APIRouter()


@router.get("/integrations/{provider}/connection")
def integration_connection(provider: str, property_id: str | None = None, user=Depends(require_user)):
    if provider not in ADAPTERS:
        raise HTTPException(404, "PMS provider not found.")
    label = capabilities(provider).display_name
    if property_id is None:
        allowed = [p.id for p in properties().values() if p.provider == provider
                   and user["email"].lower() in p.emails]
        if len(allowed) != 1:
            raise HTTPException(404, f"Select an accessible {label} property.")
        property_id = allowed[0]
    prop = authorized_property(property_id, user)
    if prop.provider != provider:
        raise HTTPException(404, f"{label} property not found.")
    cache().adapter(prop).validate_connection()
    return {"status": "connected", "provider": label, "property_id": prop.id, "property_name": prop.name}
