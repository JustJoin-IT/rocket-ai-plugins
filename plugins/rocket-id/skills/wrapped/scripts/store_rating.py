#!/usr/bin/env python3
"""Rocket ID Wrapped: one public rating of an app from the ratings its stores show.

Reads a JSON file the host's model wrote from the stores' public pages: [{"store", "rating" (1-5), "count" (the number
of ratings)}, ...]. Prints the stores' ratings averaged by their numbers of ratings, rounded half up to one decimal as
the stores show it, the total number of ratings, the stores used and the ones skipped with their reason. It opens no
network connection and reads only the given file.

Usage: python3 store_rating.py RATINGS.json
"""
import json
import sys
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path


def combine(stores):
    used, skipped, total, weighted = [], [], 0, Decimal(0)
    for store in stores:
        rating, count = store.get("rating"), store.get("count")
        if not isinstance(rating, (int, float)) or isinstance(rating, bool) or not 1 <= rating <= 5:
            skipped.append({"store": store.get("store"), "reason": "no rating from 1 to 5"})
        elif not isinstance(count, int) or isinstance(count, bool) or count < 1:
            skipped.append({"store": store.get("store"), "reason": "no number of ratings"})
        else:
            used.append(store.get("store"))
            total += count
            weighted += Decimal(str(rating)) * count
    rating = float((weighted / total).quantize(Decimal("0.1"), ROUND_HALF_UP)) if total else None
    return {"rating": rating, "count": total, "stores": used, "skipped": skipped}


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    print(json.dumps(combine(json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))), ensure_ascii=False))
