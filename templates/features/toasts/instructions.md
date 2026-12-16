# Toast messages

`frontend/toast.js` is a ready file, already in the project.

## frontend

- Before the page's main `<script>`: `<script src="toast.js"></script>`
- Replace every `alert(...)` or inline error text with `showToast(text, true)`.
- After a successful save, edit or delete: `showToast("Saved")` (or a short message).
