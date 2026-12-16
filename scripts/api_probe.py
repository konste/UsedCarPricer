"""Run the single Milestone 1 validation matrix. Cloud live entry point."""
import argparse
from collections import Counter
from datetime import UTC, datetime
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
from urllib.parse import urlsplit
from uuid import uuid4

from inventory import (
    ApiError, Client, State, Stop, ZIP, detail_url, distance_miles,
    next_position, normalize, now, vin_of,
)


def search(make=None, model=None, radius=None, **overrides):
    query = {
        "vehicle.year": f"2023-{now().year + 2}",
        "retailListing.price": "1-20000",
        "retailListing.used": "true",
        "sort": "updatedAt.desc",
        "limit": 20,
        "includes": "total",
    }
    if make:
        query["vehicle.make"] = make
    if model:
        query["vehicle.model"] = model
    if radius is not None:
        query.update(zip=ZIP, distance=radius)
    query.update(overrides)
    return query


def listing_age(value, at):
    if not isinstance(value, str):
        return "missing"
    try:
        timestamp = datetime.fromisoformat(value)
        if timestamp.tzinfo is None:
            timestamp = timestamp.replace(tzinfo=UTC)
        days = (at - timestamp).total_seconds() / 86400
    except (ValueError, OverflowError):
        return "invalid"
    if days < 0:
        return "future"
    return "0-2_days" if days <= 2 else "3-7_days" if days <= 7 else "over_7_days"


def observed_coverage(row, at, query, coverage, sellers, vins):
    if not isinstance(row, dict):
        coverage["invalid_row"] += 1
        return
    retail = row.get("retailListing")
    retail = retail if isinstance(retail, dict) else {}
    seller = retail.get("dealerId")
    if isinstance(seller, str) and seller.strip():
        sellers[seller.strip()] += 1
        coverage["dealer_id"] += 1
    coverage["dealer_name"] += bool(retail.get("dealer"))
    coverage["dealer_zip"] += bool(retail.get("zip"))
    vin = vin_of(row)
    if vin:
        vins.add(vin)
    vdp = detail_url(retail.get("vdp"))
    if vdp:
        coverage["usable_url_syntax"] += 1
        coverage["url_contains_vin"] += bool(vin and vin in vdp.upper())
        coverage["url_has_path_or_vin"] += bool(urlsplit(vdp).path.strip("/") or vin and vin in vdp.upper())
    else:
        coverage["no_usable_url"] += 1
    miles = distance_miles(row.get("location"))
    if miles is None:
        coverage["no_coordinates"] += 1
    else:
        coverage["within_50" if miles <= 50 else "outside_50"] += 1
        if "distance" in query and miles > query["distance"]:
            coverage["outside_requested_radius"] += 1
    for field in ("createdAt", "updatedAt"):
        coverage[f"{field}_{listing_age(row.get(field), at)}"] += 1


def mazda_names(facets, rows):
    """Surface safe Mazda3 spellings from the documented models facet or sample."""
    labels = facets.get("models") if isinstance(facets, dict) else None
    names = set()
    if isinstance(labels, dict):
        names.update(re.sub(r" \([\d,]+\)$", "", value) for value in labels)
    for row in rows:
        vehicle = row.get("vehicle") if isinstance(row, dict) else None
        if isinstance(vehicle, dict) and isinstance(vehicle.get("model"), str):
            names.add(vehicle["model"])
    return sorted(label for label in names if re.fullmatch(
        r"Mazda[ -]?3(?:[ -](?:Sedan|Hatchback|Sport|5-Door|4-Door))?", label, re.I
    ))


class Validation:
    def __init__(self, state, client):
        self.state = state
        self.client = client
        self.scan_reports = {}
        self.lookup_reports = {}
        self.samples = {}
        self.seller_ids = set()
        self.vins = set()
        self.selected = set()

    def scan(self, label, query, cap, collect=False):
        scan_id = self.state.start_scan(label)
        pages = seen = eligible = 0
        report = self.scan_reports[label] = {}
        coverage, reasons = Counter(), Counter()
        sellers = Counter()
        vins, names = set(), set()
        position, visited = ("page", "1"), set()
        at = now()
        status = "interrupted"
        try:
            while pages < cap:
                if position in visited:
                    raise ApiError("pagination_cycle")
                visited.add(position)
                payload = self.client.get("/listings", label, query | {position[0]: position[1]})
                rows = payload.get("data")
                links = payload.get("links")
                if not isinstance(rows, list) or not isinstance(links, dict):
                    raise ApiError("invalid_search_shape")
                total = payload.get("total")
                if type(total) is int and total >= 0:
                    report.setdefault("reported_total", total)
                pages += 1
                seen += len(rows)
                if query.get("vehicle.make") == "Mazda":
                    names.update(mazda_names(payload.get("facets"), rows))
                keep = []
                for row in rows:
                    observed_coverage(row, at, query, coverage, sellers, vins)
                    item, reason = normalize(row)
                    if reason:
                        reasons[reason] += 1
                        continue
                    if "distance" in query and item["geography"] == "shipping_or_travel_required":
                        reasons["outside_radius_in_local_search"] += 1
                        continue
                    keep.append(item)
                    if collect:
                        self.samples.setdefault(label, item)
                eligible += len(keep)
                if collect:
                    self.state.save_page(scan_id, keep)
                    self.selected.update(row["vin"] for row in keep)
                position = next_position(links.get("next"))
                self.state.scan_progress(scan_id, "in_progress", pages)
                if position is None:
                    status = "complete"
                    break
                if not rows:
                    raise ApiError("empty_page_with_next")
            else:
                status = "page_cap"
        except ApiError as exc:
            status = "failed"
            report["error"] = exc.status
        finally:
            self.state.scan_progress(scan_id, status, pages)
            self.seller_ids.update(sellers)
            self.vins.update(vins)
            report.update(status=status, pages=pages, rows=seen, unique_vins=len(vins),
                          unique_dealer_ids=len(sellers), largest_dealer_row_count=max(sellers.values(), default=0),
                          eligible_rows=eligible, coverage=dict(coverage),
                          excluded=dict(reasons), collected=collect)
            if names:
                report["mazda3_labels"] = sorted(names)
        return names

    def lookup(self, label, path, sample, query=None, decode=False):
        try:
            result = self.client.get(path, label, query)
        except ApiError as exc:
            self.lookup_reports[label] = {"status": exc.status}
            return
        data = result.get("data")
        rows = data if isinstance(data, list) else [data] if isinstance(data, dict) else []
        if decode:
            decoded = data if isinstance(data, dict) else result
            self.lookup_reports[label] = {
                "status": "ok", "matching_vin": vin_of(decoded) == sample["vin"],
                "has_make_model": bool(decoded.get("make") and decoded.get("model")),
                "vin_valid": decoded.get("vinValid") is True,
            }
            return
        valid = [row for row in rows if isinstance(row, dict)]
        matching = [row for row in valid if vin_of(row) == sample["vin"]]
        urls = {detail_url((row.get("retailListing") or {}).get("vdp")) for row in matching
                if isinstance(row.get("retailListing"), dict)}
        urls.discard(None)
        self.lookup_reports[label] = {
            "status": "ok", "rows": len(rows), "matching_vins": len(matching),
            "has_removed_at": any(bool(row.get("removedAt")) for row in matching),
            "has_details_url": bool(urls),
            "same_url_as_search": sample["vdp"] in urls,
        }

    def run(self):
        # Discovery requests have independent caps. A retry uses the same persistent
        # quota as a first attempt and may leave later probes unrun.
        self.scan("jetta_local", search("Volkswagen", "Jetta", 50), 5, collect=True)
        self.scan("compass_local", search("Jeep", "Compass", 50), 5, collect=True)
        self.scan("jetta_10_miles", search("Volkswagen", "Jetta", 10), 1)
        self.scan("jetta_national", search("Volkswagen", "Jetta"), 2, collect=True)
        labels = self.scan("mazda_make_facets_local", search("Mazda", radius=50, includes="total,facets"), 1)
        labels |= self.scan("mazda_make_facets_national", search("Mazda", includes="total,facets"), 1)
        self.scan("mazda3_exact_local", search("Mazda", "Mazda3", 50), 1)
        self.scan("mazda_space_3_local", search("Mazda", "Mazda 3", 50), 1)
        aliases = ",".join(sorted(labels | {"Mazda3", "Mazda 3", "3", "Mazda3 Sedan", "Mazda3 Hatchback"}))
        self.scan("mazda3_aliases_local", search("Mazda", aliases, 50), 5, collect=True)
        self.scan("mazda3_aliases_national", search("Mazda", aliases), 2, collect=True)
        self.scan("mazda3_local_price_control",
                  search("Mazda", aliases, 50, **{"retailListing.price": "1-30000"}), 1)
        self.scan("local_mixed_inventory", search(radius=50, includeNoPhotos="true", includeNoVdp="true"),
                  4, collect=True)
        self.scan("local_default_coverage", search(radius=50), 1)
        probes = [label for label in ("mazda3_aliases_local", "jetta_local", "compass_local",
                                     "mazda3_aliases_national") if label in self.samples]
        for index, label in enumerate(probes[:3]):
            sample = self.samples[label]
            vin = sample["vin"]
            self.lookup(f"listing_vin_{label}", f"/listings/{vin}", sample)
            if index == 0:
                self.lookup("listing_vin_query", "/listings", sample, {"vin": vin, "limit": 20})
                self.lookup("vin_decode", f"/vin/{vin}", sample, decode=True)

    def summary(self):
        monthly, milestone = self.state.usage()
        return {
            "probes": self.scan_reports, "vin_probes": self.lookup_reports,
            "unique_dealer_ids_across_samples": len(self.seller_ids),
            "unique_vins_across_samples": len(self.vins), "eligible_unique_vins_in_run": len(self.selected),
            "attempted_this_run": self.client.attempts, "outcomes": dict(self.client.outcomes),
            "accounted_last_31_days": monthly, "accounted_additional_milestone_calls": milestone,
        }


def import_baseline(state, artifact_dir):
    """Import the previous run's optional short-lived artifact into private state."""
    if state.db.execute("SELECT 1 FROM scans WHERE probe='baseline_49721570590'").fetchone():
        return "previously_imported"
    source = artifact_dir / "listings.json" if artifact_dir else None
    if not source or not source.is_file():
        return "artifact_unavailable"
    try:
        with source.open(encoding="utf-8") as file:
            listings = json.load(file)
        expected = {"Jetta": 53, "Compass": 76, "Mazda3": 0}
        if not isinstance(listings, dict) or set(listings) != set(expected):
            return "unexpected_artifact_shape"
        if any(not isinstance(listings[k], list) or len(listings[k]) != n for k, n in expected.items()):
            return "unexpected_artifact_shape"
        keep = [item for rows in listings.values() for row in rows if (item := normalize(row)[0])]
    except (OSError, ValueError, TypeError):
        return "unreadable_artifact"
    return "imported" if state.import_baseline(keep) else "previously_imported"


class PrivateGitState:
    def __init__(self, checkout):
        self.checkout = checkout

    def git(self, *args, allowed=(0,)):
        result = subprocess.run(["git", "-C", str(self.checkout), *args], check=False,
                                capture_output=True, timeout=90)
        if result.returncode not in allowed:
            raise Stop("Private inventory checkpoint failed; no further API calls were authorized")
        return result.returncode

    def __call__(self):
        self.git("add", "--", "inventory.sqlite3")
        if self.git("diff", "--cached", "--quiet", allowed=(0, 1)):
            self.git("-c", "user.name=UsedCarPricer inventory",
                     "-c", "user.email=41898282+github-actions[bot]@users.noreply.github.com",
                     "commit", "-qm", "Checkpoint inventory state")
        # No force push. A stale or competing runner cannot spend from its old ledger.
        self.git("push", "--quiet", "origin", "HEAD")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--private-checkout", type=Path, required=True)
    parser.add_argument("--baseline-dir", type=Path)
    args = parser.parse_args()
    key = os.environ.get("AUTODEV_API_KEY", "").strip()
    if not key:
        raise SystemExit("AUTODEV_API_KEY is unavailable")
    checkout = args.private_checkout.resolve()
    if not (checkout / ".git").is_dir() or (checkout / "inventory.sqlite3").is_symlink():
        raise SystemExit("A dedicated private state Git checkout is required")
    state = State(checkout / "inventory.sqlite3", PrivateGitState(checkout))
    validation = Validation(state, Client(key, state, uuid4().hex))
    failed = False
    baseline_status = "unavailable"
    try:
        baseline_status = import_baseline(state, args.baseline_dir)
        validation.run()
    except Stop as exc:
        failed = True
        print(str(exc))
    except (OSError, sqlite3.Error, subprocess.SubprocessError):
        failed = True
        print("Local or private-state operation failed; validation stopped")
    finally:
        try:
            state.checkpoint()
        except (Stop, OSError, subprocess.SubprocessError):
            failed = True
            print("Final private inventory checkpoint failed")
        summary = validation.summary()
        summary["baseline_import"] = baseline_status
        print(json.dumps(summary, indent=2, sort_keys=True))
        if "GITHUB_STEP_SUMMARY" in os.environ:
            with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as out:
                out.write("## Auto.dev feasibility totals\n\n```json\n" +
                          json.dumps(summary, indent=2, sort_keys=True) + "\n```\n")
        state.db.close()
    # Missing lookup samples and required failed discovery queries need review.
    partial = any(row["status"] in ("failed", "interrupted") for row in validation.scan_reports.values())
    return int(failed or partial or not validation.lookup_reports)


if __name__ == "__main__":
    raise SystemExit(main())
