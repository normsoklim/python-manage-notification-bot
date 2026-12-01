"""Fake people and leave-type mapping. All data is made up."""

# employee_id = attendance ID. Email is how an incoming request is matched to an employee (lowercase).
EMPLOYEES = [
    {"employee_id": "E001", "email": "chan.vireak@test.local", "full_name": "Chan Vireak", "manager_id": None},
    {"employee_id": "E101", "email": "sok.dara@test.local", "full_name": "Sok Dara", "manager_id": "E001"},
    {"employee_id": "E102", "email": "lim.sreyneang@test.local", "full_name": "Lim Sreyneang", "manager_id": "E001"},
    {"employee_id": "E103", "email": "heng.pisey@test.local", "full_name": "Heng Pisey", "manager_id": "E001"},
]

# Leave type on the request -> attendance leave type code
LEAVE_TYPE_MAP = {"Annual": "ANNUAL", "Sick": "SICK", "Personal": "PERSONAL", "Unpaid": "UNPAID"}

LEAVE_LABELS = {"Annual": "Annual leave", "Sick": "Sick leave", "Personal": "Personal leave", "Unpaid": "Unpaid leave"}


def seed(conn) -> None:
    """Idempotent: inserts the fake people if missing (manager first, for the self FK)."""
    for e in EMPLOYEES:
        conn.execute(
            "INSERT OR IGNORE INTO leave_employees (employee_id, email, full_name, manager_id) "
            "VALUES (:employee_id, :email, :full_name, :manager_id)", {**e, "email": e["email"].lower()})
    conn.commit()


# Prototype mapping: the person whose Telegram ID equals DEV_TELEGRAM_CHAT_ID (me) acts as this manager on /start.
DEMO_MANAGER_ID = "E001"

