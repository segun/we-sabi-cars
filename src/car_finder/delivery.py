"""Persist a reply and its optional photos until Telegram accepts them."""

from dataclasses import dataclass, field
import json


@dataclass(frozen=True)
class Delivery:
    text: str
    photos: list[dict[str, str]] = field(default_factory=list)
    reservation_id: str | None = None
    invoice: dict | None = None
    vin_reservation_id: str | None = None
    listings: list[dict[str, str]] = field(default_factory=list)
    scheduled: bool = False

    def serialize(self) -> str:
        return json.dumps({"delivery_version": 1, "text": self.text, "photos": self.photos,
                           "reservation_id": self.reservation_id, "invoice": self.invoice,
                           "vin_reservation_id": self.vin_reservation_id,
                           "listings": self.listings, "scheduled": self.scheduled}, ensure_ascii=False)

    @classmethod
    def deserialize(cls, value: str) -> "Delivery":
        try:
            data = json.loads(value)
            if isinstance(data, dict) and data.get("delivery_version") == 1:
                return cls(data["text"], data.get("photos", []), data.get("reservation_id"),
                           data.get("invoice"), data.get("vin_reservation_id"),
                           data.get("listings", []), data.get("scheduled", False))
        except (ValueError, KeyError, TypeError):
            pass
        # Pending replies created by the previous version were plain text.
        return cls(value)
