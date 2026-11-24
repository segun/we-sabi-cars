"""Shared administrator-selected models, read at the start of each request."""

from dataclasses import asdict, replace
from datetime import datetime, timezone

from car_finder.config import AgentModels
from car_finder.database import Database


AGENT_ROLES = (
    ("criteria", "Criteria interpreter"),
    ("conversation", "Conversation agent"),
    ("search", "Search agent"),
    ("photo_search", "Search agent for plans with photos"),
    ("location", "Location verifier"),
    ("schedule", "Schedule assistant"),
)

# All four models support structured outputs and the Responses API web tool.
# Prices per million tokens, standard processing, checked 23 November 2026.
MODEL_OPTIONS = (
    {"id": "gpt-6-luna", "label": "GPT-6 Luna", "input": "0.10", "output": "0.50"},
    {"id": "gpt-6.1-terra", "label": "GPT-6.1 Terra", "input": "1.00", "output": "5.00"},
    {"id": "gpt-6.2-sol", "label": "GPT-6.2 Sol", "input": "2.00", "output": "10.00"},
    {"id": "gpt-6.2-astra", "label": "GPT-6.2 Astra", "input": "8.00", "output": "40.00"},
)


class AgentModelStore:
    def __init__(self, database: Database):
        self.db = database
        with database.transaction(write=True) as q:
            q.execute("""CREATE TABLE IF NOT EXISTS agent_model_settings (
                role VARCHAR(32) PRIMARY KEY, model VARCHAR(100) NOT NULL,
                updated_at VARCHAR(40) NOT NULL
            )""")

    def resolve(self, defaults: AgentModels) -> AgentModels:
        with self.db.transaction() as q:
            rows = q.execute("SELECT role, model FROM agent_model_settings").fetchall()
        valid_roles = {role for role, _ in AGENT_ROLES}
        overrides = {row["role"]: row["model"] for row in rows if row["role"] in valid_roles}
        return replace(defaults, **overrides)

    def describe(self, defaults: AgentModels) -> dict:
        return {"models": asdict(self.resolve(defaults)),
                "roles": [{"id": role, "label": label} for role, label in AGENT_ROLES],
                "options": list(MODEL_OPTIONS)}

    def save(self, models: object) -> None:
        roles = {role for role, _ in AGENT_ROLES}
        choices = {option["id"] for option in MODEL_OPTIONS}
        if not isinstance(models, dict) or not models:
            raise ValueError("Select at least one agent and model")
        if any(not isinstance(role, str) or role not in roles or
               not isinstance(model, str) or model not in choices for role, model in models.items()):
            raise ValueError("Choose a valid agent and a supported model")
        now = datetime.now(timezone.utc).isoformat()
        with self.db.transaction(write=True) as q:
            for role, model in models.items():
                q.execute(self.db.ignore_insert +
                          " INTO agent_model_settings(role, model, updated_at) VALUES (?, ?, ?)", (role, model, now))
                q.execute("UPDATE agent_model_settings SET model=?, updated_at=? WHERE role=?", (model, now, role))
