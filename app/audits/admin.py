"""Keep audit reports on the unit-scoped, permission-checked application screens.

Audit PDFs are private. They are deliberately not registered in Django admin,
where the unit-level auditor access rules and download headers would be bypassed.
"""
