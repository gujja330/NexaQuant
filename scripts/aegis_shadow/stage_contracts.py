"""Audited local input surfaces for inherited calculation workers."""
from dataclasses import dataclass
import hashlib
from pathlib import Path

from scripts.aegis_local_state import contained, digest


@dataclass(frozen=True)
class Contract:
    command: tuple
    inputs: tuple
    outputs: tuple
    sources: tuple


# A changed inherited reader may introduce a new dependency. Invalidate
# the contract itself until its read surface has been reviewed again.
MOMENTUM = (("backend/research/short_term_momentum.py", "3ace5ae5a122807238bca287276601cbd1b70fdf4c3a6ed96ca397341f31bfe1"),)
ROTATION = (
    ("backend/__init__.py", "af62405483b12bba2657dd5858fdedc4d255726881af208b537417becf9140e3"),
    ("backend/recommendation/__init__.py", "01cfe251f7b16083a2329901a47fcd6faffc0cda9269b1afef722ef3b42eb7f2"),
    ("backend/recommendation/types.py", "813a4f805fd4f12670f9205988f84fd0ffba0925bdd1da293fc5f5e0e10d54f7"),
    ("backend/recommendation/engine.py", "33855508d0eda8c8ce4445d216562b7f892af1fd03cbd585dcd4643cf15fab73"),
    ("backend/recommendation/conflict.py", "d9a2795c84dcb3302897633c68bc9268744bd728594542fb8578d204dbd79f3f"),
    ("backend/recommendation/calibration.py", "1354840a12afb86a20af55116f4da0f38c3660f6c2056ac4a389f081e47da74e"),
    ("backend/recommendation/regime_adjust.py", "143708b4f2419f1c140c48c923b1e8610986a0913fcacb1efad4adc54b045d70"),
    ("backend/recommendation/classifier.py", "c114019f6129e502bb3e1cc99941dbc1589aa3db5bce3faf13b15285ac570340"),
    ("backend/recommendation/explainer.py", "89e1af78a2c2dc7f56179c465c456ab3adc53ed20b3bdf36c8fb9f70da3552f6"),
    ("backend/recommendation/capital_rotation/__init__.py", "fb2a39049a491d25d0b6f816af3de1e3ebc909578eec0672b88bf585f46c9a81"),
    ("backend/recommendation/capital_rotation/run.py", "53a80b5eefaa6cc40964585670c87ed8a97d0cfeb3ba28e8bff257d8e3945950"),
    ("backend/recommendation/capital_rotation/engine.py", "25f0109958ee98a439fd55b50fa7c481af2838856b3437a7a376b0ab7bad5ec2"),
)
INDIA_BENCHMARK = (
    ("research/benchmark/run.py", "02e30379d3de6157d5838e3eef8dd40330d85098f97b5ae9620b515a73a16275"),
    ("research/benchmark/__init__.py", "bc342cfda3a836a4b826b12dd29cf57698ff1935b8a3e08651e940380790eaa2"),
    ("research/benchmark/lib/__init__.py", "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"),
    ("research/benchmark/lib/benchmark.py", "4e5e001f9f167ed6a3c2f45e944ff58245b1e672a0a104735af1b150ff26e10d"),
)


def contract_for(binding, market):
    raw, reports = ("data/raw/india", "reports") if market == "india" else ("usa/data/raw/us", "usa/reports")
    bars = f"{raw}/*_D1.parquet"
    momentum = "short_term_momentum_producer" if market == "india" else "short_term_momentum_producer_usa"
    if binding.name == momentum:
        return Contract((MOMENTUM[0][0], "--market", market),
                        (bars, f"reports/context/sector_context_{market}.json", "reports/sector_cache.json",
                         f"reports/investability_shadow_{market}.json", f"reports/investability_{market}.json"),
                        (f"reports/research/short_term_momentum_{market}.json",), MOMENTUM)
    if binding.name == "capital_rotation":
        return Contract(("backend/recommendation/capital_rotation/run.py", "--market", market),
                        tuple(f"{reports}/{name}.json" for name in
                              ("portfolio_v3", "recommendations_v3", "macro_regime", "sector_context")),
                        (f"{reports}/rotation_plan.json",), ROTATION)
    if binding.name == "benchmark" and market == "india":
        return Contract(("research/benchmark/run.py",), ("reports/learning.parquet", bars),
                        ("reports/benchmark.json",), INDIA_BENCHMARK)
    return None


def external_contract_for(binding, market):
    if market == "usa" and binding.name == "ingest_corporate_actions":
        source = "usa/research/corporate_actions/run.py"
        return Contract((source,), ("usa/reports/universe.json",),
                        ("usa/data/raw/us/corporate_actions.parquet", "usa/reports/corporate_actions_summary.json"),
                        ((source, "8f042014d6fc31aba6403301ca352858c39332ca70f9dc76c79c42cd5080e40a"),))
    return None


def source_matches(work, contract):
    for name, expected in contract.sources:
        source = contained(work, Path(name)).read_text(encoding="utf-8-sig")
        if hashlib.sha256(source.encode()).hexdigest() != expected:
            return False
    return True


def input_files(work, patterns):
    files = {}
    for pattern in patterns:
        matches = {}
        for path in sorted(work.glob(pattern)):
            relative = path.relative_to(work)
            matches[relative.as_posix()] = digest(contained(work, relative))
        files[pattern] = matches
    return files
