"""One-off, read-only WRDS pilot. Writes data and reports outside the repository."""

import argparse
from contextlib import closing
from getpass import getpass
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

import numpy as np
import pandas as pd


ROOT = Path(__file__).resolve().parents[1]
LOCAL_PRICES = ROOT / "data/daily_adjusted_current.csv"
UNIVERSE = ROOT / "data/universe_current.csv"
CONFIG = ROOT / "reports/current/effective_config.json"
SYMBOLS = ("ALL", "TRV")
DAILY_FIELDS = {"permno", "dlycaldt", "dlyprc", "dlyprcflg", "dlyret", "dlyvol"}
INFO_FIELDS = {
    "permno", "ticker", "issuernm", "securitytype", "securitysubtype",
    "secinfostartdt", "secinfoenddt",
}


def write_json(path, obj):
    path.write_text(json.dumps(obj, indent=2, allow_nan=False) + "\n")


def local_prices():
    frame = pd.read_csv(LOCAL_PRICES, usecols=["date", "symbol", "close", "volume"], parse_dates=["date"])
    frame = frame[frame.symbol.isin(SYMBOLS)].copy()
    check_keys(frame, "Local")
    if not np.isfinite(frame[["close", "volume"]].to_numpy(dtype=float)).all():
        raise ValueError("Local: missing or non-finite close/volume.")
    if (frame.close <= 0).any() or (frame.volume < 0).any():
        raise ValueError("Local: nonpositive close or negative volume.")
    return frame


def check_keys(frame, label):
    if frame.empty or set(frame.symbol) != set(SYMBOLS) or frame.date.isna().any():
        raise ValueError(f"{label}: missing stock or date.")
    duplicates = int(frame.duplicated(["date", "symbol"]).sum())
    if duplicates:
        raise ValueError(f"{label}: {duplicates} duplicate date/symbol observations.")


def date_grid(frame):
    return frame.pivot(index="date", columns="symbol", values="close").reindex(columns=SYMBOLS)


def inspect_wrds(cur, local_start):
    cur.execute(
        """SELECT table_name, column_name, data_type FROM information_schema.columns
           WHERE table_schema = 'crsp' AND table_name IN ('stkdlysecuritydata', 'stksecurityinfohist')
           ORDER BY table_name, ordinal_position"""
    )
    schema = {"stkdlysecuritydata": {}, "stksecurityinfohist": {}}
    for table, field, dtype in cur.fetchall():
        schema[table][field] = dtype
    for table, required in zip(schema, (DAILY_FIELDS, INFO_FIELDS)):
        if missing := required - schema[table].keys():
            raise ValueError(f"crsp.{table}: columns missing or not visible: {', '.join(sorted(missing))}")

    cur.execute(
        """SELECT ticker, permno, array_agg(DISTINCT issuernm ORDER BY issuernm)
           FROM crsp.stksecurityinfohist
           WHERE ticker IN ('ALL', 'TRV') AND securitytype = 'EQTY' AND securitysubtype = 'COM'
             AND ((ticker = 'ALL' AND issuernm ILIKE '%%ALLSTATE%%')
               OR (ticker = 'TRV' AND issuernm ILIKE '%%TRAVELERS%%'))
             AND secinfostartdt <= CURRENT_DATE AND secinfoenddt >= %s
           GROUP BY ticker, permno
           ORDER BY ticker, permno""",
        (local_start,),
    )
    identities = {}
    for symbol, permno, names in cur.fetchall():
        if symbol in identities:
            raise ValueError(f"CRSP has multiple matching PERMNOs for {symbol}; no prices downloaded.")
        identities[symbol] = {"permno": int(permno), "issuer_names": names}
    if identities.keys() != set(SYMBOLS):
        raise ValueError(f"CRSP could not confirm the equity identity for {sorted(set(SYMBOLS) - identities.keys())}.")
    for symbol in SYMBOLS:
        identity = identities[symbol]
        cur.execute(
            """SELECT dlycaldt FROM crsp.stkdlysecuritydata
               WHERE permno = %s AND dlycaldt IS NOT NULL ORDER BY dlycaldt DESC LIMIT 1""",
            (identity["permno"],),
        )
        row = cur.fetchone()
        if row is None or row[0] is None:
            raise ValueError(f"CRSP returned no available daily date for {symbol} ({identity['permno']}).")
        identity["latest_date"] = row[0].isoformat()
    return {"columns_in_crsp": schema, "securities": identities}


def fetch_wrds(out, common_local, required):
    import psycopg2
    from wrds.sql import WRDS_POSTGRES_DB, WRDS_POSTGRES_HOST, WRDS_POSTGRES_PORT

    user, password = getpass("WRDS username (hidden): ").strip(), getpass("WRDS password (hidden): ")
    if not user or not password:
        raise ValueError("WRDS username and password are both required.")
    print("Connecting to WRDS. Approve Duo if prompted.", flush=True)
    try:
        with closing(psycopg2.connect(
            host=WRDS_POSTGRES_HOST, port=WRDS_POSTGRES_PORT, dbname=WRDS_POSTGRES_DB,
            user=user, password=password, sslmode="require", connect_timeout=90,
        )) as conn:
            with conn.cursor() as cur:
                cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
                cur.execute("SET LOCAL statement_timeout = '90s'")
                cur.execute("SELECT 1")
                if cur.fetchone() != (1,):
                    raise ValueError("WRDS SELECT 1 returned an unexpected result.")
                meta = inspect_wrds(cur, common_local[0].date())
                write_json(out / "wrds_metadata.json", meta)
                for symbol, identity in meta["securities"].items():
                    print(f"{symbol}: PERMNO {identity['permno']} ({', '.join(identity['issuer_names'])}); "
                          f"latest CRSP daily date {identity['latest_date']}", flush=True)

                ids = {identity["permno"]: symbol for symbol, identity in meta["securities"].items()}
                latest = min(pd.Timestamp(item["latest_date"]) for item in meta["securities"].values())
                overlap = common_local[common_local <= latest]
                if len(overlap) < required:
                    raise ValueError(f"Only {len(overlap)} local common dates fall within the available CRSP cutoff.")
                # Bound the download to roughly three years for just these two PERMNOs.
                start, end = overlap[-min(len(overlap), required + 20)].date(), overlap[-1].date()
                print(f"Downloading only ALL and TRV daily rows from {start} through {end}.", flush=True)
                cur.execute(
                    """SELECT permno, dlycaldt, dlyprc, dlyprcflg, dlyret, dlyvol
                       FROM crsp.stkdlysecuritydata
                       WHERE permno IN (%s, %s) AND dlycaldt BETWEEN %s AND %s
                       ORDER BY permno, dlycaldt""",
                    (*ids, start, end),
                )
                remote = pd.DataFrame(cur.fetchall(), columns=[
                    "permno", "date", "actual_close", "close_flag", "total_return", "volume",
                ])
    except psycopg2.Error as exc:
        message = (exc.pgerror or str(exc)).strip()
        for secret in sorted({user, password}, key=len, reverse=True):
            message = message.replace(secret, "<redacted>")
        raise ValueError(f"WRDS: {message}") from None
    remote["symbol"] = remote.permno.map(ids)
    remote["date"] = pd.to_datetime(remote.date)
    return remote, pd.Timestamp(start), pd.Timestamp(end)


def matched_prices(local, remote, start, end, required):
    check_keys(remote, "CRSP")
    remote = remote.sort_values(["symbol", "date"]).copy()
    local = local[local.date.between(start, end)].copy()
    local_grid = date_grid(local)
    dates = local_grid.index.union(pd.DatetimeIndex(remote.date.unique())).sort_values()
    remote_grid = remote.pivot(index="date", columns="symbol", values="actual_close")
    counts = {
        "window_start": str(start.date()), "window_end": str(end.date()),
        "local_rows": len(local), "crsp_rows": len(remote),
        "duplicates": {"local": 0, "crsp": 0},
        "missing_on_union_of_observed_sessions": {
            "local": local_grid.reindex(dates).isna().sum().astype(int).to_dict(),
            "crsp": remote_grid.reindex(dates).isna().sum().astype(int).to_dict(),
        },
    }
    if any(counts["missing_on_union_of_observed_sessions"]["crsp"].values()):
        raise ValueError(f"CRSP has missing observations on observed trading dates: {counts}")
    for field in ("actual_close", "total_return", "volume"):
        remote[field] = pd.to_numeric(remote[field], errors="coerce").astype(float)
    invalid_closes = ~(np.isfinite(remote.actual_close) & (remote.actual_close > 0) & remote.close_flag.eq("TR"))
    if invalid_closes.any():
        raise ValueError(f"CRSP: {int(invalid_closes.sum())} missing or non-trade closing prices (expected TR flag).")
    if (~np.isfinite(remote.volume) | (remote.volume < 0)).any():
        raise ValueError("CRSP has missing/invalid volume.")
    common = local_grid.dropna().index.intersection(remote_grid.dropna().index).sort_values()
    if len(common) < required:
        raise ValueError(f"Only {len(common)} matched sessions, need {required}. Data checks: {counts}")
    common = common[-required:]

    # Compound on the complete CRSP date grid before dropping unmatched dates.
    # The first day's return is unnecessary: the chain is anchored at the cutoff close.
    for _, rows in remote.groupby("symbol", sort=False):
        growth = 1.0 + rows.total_return.to_numpy(copy=True)
        growth[0] = 1.0
        if not np.isfinite(growth).all() or (growth <= 0).any():
            raise ValueError(f"CRSP has missing or invalid total returns for {rows.symbol.iloc[0]}.")
        levels = np.cumprod(growth)
        anchor = np.flatnonzero(rows.date.eq(common[-1]))[0]
        remote.loc[rows.index, "close"] = levels / levels[anchor] * rows.actual_close.iloc[anchor]
    columns = ["date", "symbol", "close", "volume"]
    a = local.loc[local.date.isin(common), columns].sort_values(["date", "symbol"])
    b = remote.loc[remote.date.isin(common), columns + ["actual_close"]].sort_values(["date", "symbol"])
    if not a[columns[:2]].reset_index(drop=True).equals(b[columns[:2]].reset_index(drop=True)):
        raise ValueError("Matched scanner inputs do not have identical dates and symbols.")
    counts.update(first_date=str(common[0].date()), cutoff=str(common[-1].date()), common_sessions=len(common))
    return a, b, counts


def run_scanner(prices, out, cfg, universe, cutoff, source):
    from pairs_scanner.backtest import walk_forward_backtest
    from pairs_scanner.report import write_reports
    from pairs_scanner.scanner import _same_candidate_group, _setup_label, scan_pairs

    ranked, diagnostics = scan_pairs(prices, universe, cfg)
    write_reports(ranked, diagnostics, out, cfg, f"{cutoff} ({source}, matched ALL/TRV)")
    aligned = date_grid(prices)
    y, x = np.log(aligned.to_numpy()).T
    bt = walk_forward_backtest(y, x, cfg)
    z = float(bt.zscores[-1])
    setup = _setup_label(z, int(bt.entry_directions[-1]), cfg.stop_z)

    correlation_input = aligned.tail(max(cfg.min_history_days, cfg.formation_days + cfg.validation_days))
    corr = float(np.log(correlation_input).diff().tail(cfg.correlation_lookback).corr().iloc[0, 1])
    failed = []

    def minimum_gate(name, actual, threshold):
        if np.isnan(actual):
            failed.append(f"{name} unavailable (minimum {threshold:g})")
        elif actual < threshold:
            failed.append(f"{name}: {actual:.6g} < {threshold:g}")

    def maximum_gate(name, actual, threshold):
        if np.isnan(actual):
            failed.append(f"{name} unavailable (maximum {threshold:g})")
        elif actual > threshold:
            failed.append(f"{name}: {actual:.6g} > {threshold:g}")

    statistical = economic = None
    if ranked.empty:
        for symbol, row in diagnostics.iterrows():
            minimum_gate(f"{symbol} history", row.history_days, cfg.min_history_days)
            minimum_gate(f"{symbol} average dollar volume", row.avg_dollar_volume, cfg.min_avg_dollar_volume)
            minimum_gate(f"{symbol} last price", row.last_price, cfg.min_price)
            if not row.shortable:
                failed.append(f"{symbol} is not shortable in the local universe.")
        if not _same_candidate_group(*SYMBOLS, universe, cfg.candidate_scope):
            failed.append(f"Candidate scope {cfg.candidate_scope!r} excludes this pair.")
        minimum_gate("Return correlation", corr, cfg.min_return_correlation)
        if not failed:
            raise ValueError("The scanner returned no pair but no candidate-generation gate was identified.")
    else:
        if len(ranked) != 1 or tuple(ranked.loc[0, ["first_symbol", "second_symbol"]]) != SYMBOLS:
            raise ValueError("The scanner did not return the expected ALL/TRV pair.")
        row = ranked.iloc[0]
        if not np.isclose(row.current_zscore, z, equal_nan=True) or row.setup != setup:
            raise ValueError("Scanner and backtest did not agree on the latest raw signal.")
        statistical, economic = bool(row.passes_statistical_filters), bool(row.passes_economic_filters)
        maximum_gate("Formation cointegration p-value", row.coint_pvalue, cfg.max_coint_pvalue)
        maximum_gate("Current cointegration p-value", row.current_coint_pvalue, cfg.max_coint_pvalue)
        maximum_gate("FDR q-value", row.fdr_qvalue, cfg.max_fdr_qvalue)
        minimum_gate("Hedge ratio", row.hedge_ratio, cfg.min_hedge_ratio)
        maximum_gate("Hedge ratio", row.hedge_ratio, cfg.max_hedge_ratio)
        minimum_gate("Half-life", row.half_life, cfg.min_half_life)
        maximum_gate("Half-life", row.half_life, cfg.max_half_life)
        minimum_gate("Rolling stability pass rate", row.stability_pass_rate, cfg.min_stability_pass_rate)
        minimum_gate("Out-of-sample Sharpe", row.oos_sharpe, cfg.min_oos_sharpe)
        minimum_gate("Out-of-sample closed trades", row.oos_trades, cfg.min_oos_trades)
        minimum_gate("Out-of-sample win rate", row.oos_win_rate, cfg.min_oos_win_rate)
        minimum_gate("Out-of-sample maximum drawdown", row.oos_max_drawdown, -cfg.max_oos_drawdown)
        if bool(row.passes_default_filters) != (not failed):
            raise ValueError("Pilot filter diagnostics disagree with the scanner.")
    return {
        "zscore": z if np.isfinite(z) else None, "raw_setup": setup,
        "return_correlation": corr if np.isfinite(corr) else None,
        "passed_candidate_screen": not ranked.empty, "passed_all_filters": not failed,
        "passed_statistical_filters": statistical, "passed_economic_filters": economic,
        "failed_filters": failed,
    }


def compare(out):
    from pairs_scanner.config import ScannerConfig
    from pairs_scanner.data import load_prices, load_universe

    local = load_prices(out / "local_matched.csv")
    crsp = load_prices(out / "crsp_matched.csv")
    if not local[["date", "symbol"]].equals(crsp[["date", "symbol"]]):
        raise ValueError("The saved scanner inputs no longer have identical date/symbol keys.")
    cfg = ScannerConfig.from_json(CONFIG)
    universe = load_universe(UNIVERSE).loc[list(SYMBOLS)]
    counts = json.loads((out / "data_checks.json").read_text())
    results = {
        "pair": "/".join(SYMBOLS), "cutoff": counts["cutoff"], "common_sessions": counts["common_sessions"],
        "local": run_scanner(local, out / "local_report", cfg, universe, counts["cutoff"], "Local"),
        "crsp": run_scanner(crsp, out / "crsp_report", cfg, universe, counts["cutoff"], "CRSP"),
        "adjustment": (
            "CRSP close is the cumulative product of (1 + DlyRet), which includes distributions "
            "and corporate-action adjustments, scaled so it equals DlyPrc at the matched cutoff. "
            "actual_close is unadjusted DlyPrc with the TR (closing trade) flag; volume is raw DlyVol."
        ),
    }
    if results["local"]["zscore"] is not None and results["crsp"]["zscore"] is not None:
        results["zscore_difference_crsp_minus_local"] = results["crsp"]["zscore"] - results["local"]["zscore"]
    write_json(out / "comparison.json", results)
    print(json.dumps(results, indent=2), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--compare", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.compare:
        compare(args.compare)
        return

    cfg = json.loads(CONFIG.read_text())
    required = max(756, cfg["min_history_days"], cfg["formation_days"] + cfg["validation_days"])
    local = local_prices()
    common = date_grid(local).dropna().index
    if len(common) < required:
        raise ValueError(f"Local file has only {len(common)} common sessions; need {required}.")
    scanner_python = ROOT / ".venv/bin/python"
    if not os.access(scanner_python, os.X_OK):
        raise ValueError(f"Existing scanner Python not found: {scanner_python}")

    out = Path(tempfile.mkdtemp(prefix="crsp-pilot-all-trv-", dir=ROOT.parent))
    print(f"Pilot output directory: {out}", flush=True)
    remote, start, end = fetch_wrds(out, common, required)
    local_matched, crsp_matched, counts = matched_prices(local, remote, start, end, required)
    local_matched.to_csv(out / "local_matched.csv", index=False)
    crsp_matched.to_csv(out / "crsp_matched.csv", index=False)
    write_json(out / "data_checks.json", counts)
    print(json.dumps(counts, indent=2), flush=True)
    subprocess.run(
        [str(scanner_python), "-B", str(Path(__file__).resolve()), "--compare", str(out)], check=True,
    )


if __name__ == "__main__":
    try:
        main()
    except ValueError as exc:
        raise SystemExit(str(exc)) from None
    except subprocess.CalledProcessError as exc:
        raise SystemExit(exc.returncode) from None
