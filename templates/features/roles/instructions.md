# Admin-only deletes

Needs the `auth` pack: `backend/auth.py` already has `require_admin`.

## backend

- In `backend/main.py`, every DELETE route gets the admin check as a parameter:
  `def delete_<thing>(<thing>_id: int, user: dict = Depends(auth.require_admin)):`
  (import `Depends` from fastapi and `from backend import auth`).
- Keep the rest of the route as it is.
