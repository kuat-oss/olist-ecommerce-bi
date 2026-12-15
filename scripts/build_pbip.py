# Builds the Power BI project (PBIP) in powerbi/OlistBI.* from:
#   - the Parquet exports in powerbi/data (column names and types)
#   - the DAX measures in powerbi/measures.dax
# usage: python scripts/build_pbip.py
#
# PBIP is Power BI's text-based project format (semantic model in TMDL, report
# in PBIR JSON), so every table, relationship, measure and visual is reviewable
# in Git. Open powerbi/OlistBI.pbip in Power BI Desktop.
import json
import re
import shutil
import uuid
from pathlib import Path

import duckdb

ROOT = Path(__file__).resolve().parents[1]
PBI = ROOT / "powerbi"
NAME = "OlistBI"
MODEL = PBI / f"{NAME}.SemanticModel"
REPORT = PBI / f"{NAME}.Report"
DEFAULT_FOLDER = r"C:\olist-ecommerce-bi\powerbi\data" + "\\"

TABLES = ["dim_date", "dim_customer", "dim_product", "dim_seller", "fct_orders", "fct_order_items"]
HIDDEN = {
    "fct_orders": {"date_key", "customer_key"},
    "fct_order_items": {"date_key", "customer_key", "product_key", "seller_key", "order_id"},
    "dim_date": {"date_key"},
}
RELATIONSHIPS = [
    ("fct_orders", "date_key", "dim_date", "date_key"),
    ("fct_orders", "customer_key", "dim_customer", "customer_key"),
    ("fct_order_items", "date_key", "dim_date", "date_key"),
    ("fct_order_items", "customer_key", "dim_customer", "customer_key"),
    ("fct_order_items", "product_key", "dim_product", "product_key"),
    ("fct_order_items", "seller_key", "dim_seller", "seller_key"),
]
# duckdb type -> (TMDL dataType, Power Query type)
TYPES = {
    "VARCHAR": ("string", "type text"),
    "INTEGER": ("int64", "Int64.Type"),
    "BIGINT": ("int64", "Int64.Type"),
    "DOUBLE": ("double", "type number"),
    "BOOLEAN": ("boolean", "type logical"),
    "DATE": ("dateTime", "type date"),
}
EXTRA_MEASURES = {
    # not in measures.dax because they are only needed by report visuals
    "dim_customer": [
        ("Customers", "CALCULATE ( COUNTROWS ( dim_customer ), dim_customer[orders] > 0 )", "#,0", "Customers"),
    ],
}
CALC_COLUMNS = {
    "fct_orders": [
        ("Months Since First",
         "DATEDIFF ( RELATED ( dim_customer[cohort_month] ), RELATED ( dim_date[date] ), MONTH )",
         "int64", "0"),
    ],
}
ROLES = [("Northeast manager", "dim_customer", '[region] = "Northeast"')]

T = "\t"


def tag(*parts: str) -> str:
    """Stable lineage tags so re-running the script gives the same files."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, "olist-bi/" + "/".join(parts)))


def q(name: str) -> str:
    """Quote a TMDL object name when it has spaces or symbols."""
    return name if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) else "'" + name.replace("'", "''") + "'"


def fmt_for(name: str) -> str | None:
    n = name.lower()
    if name == "Late Delivery Status":
        return None
    if "%" in name or "share" in n or "rate" in n or name == "Late Delivery Target":
        return "0.0%"
    if "review" in n and "reviewed" not in n:
        return "0.00"
    if "days" in n:
        return "0.0"
    if "rank" in n:
        return "0"
    return "#,0"


def parse_measures() -> dict[str, list[tuple[str, str, str]]]:
    """Read MEASURE table[name] = expr blocks and their section comments."""
    text = (PBI / "measures.dax").read_text()
    body = text.split("DEFINE", 1)[1].split("EVALUATE", 1)[0]
    out: dict[str, list] = {}
    folder = "Measures"
    current = None
    for line in body.splitlines():
        s = line.strip()
        sec = re.match(r"// -+ (.+?) (\(|-)", s)
        if sec:
            folder = sec.group(1).split("(")[0].strip().capitalize()
            continue
        m = re.match(r"MEASURE (\w+)\[(.+?)\] =\s*(.*)", s)
        if m:
            current = [m.group(1), m.group(2), [m.group(3)] if m.group(3) else [], folder]
            out.setdefault(m.group(1), []).append(current)
            continue
        if current and s and not s.startswith("//"):
            current[2].append(s)
    return {t: [(name, " ".join(expr).replace("( ", "( ").strip(), f) for _, name, expr, f in ms]
            for t, ms in out.items()}


def table_tmdl(table: str, columns, measures) -> str:
    lines = [f"table {q(table)}", f"{T}lineageTag: {tag(table)}"]
    if table == "dim_date":
        lines.append(f"{T}dataCategory: Time")
    lines.append("")
    for name, expr, folder in measures:
        lines.append(f"{T}measure {q(name)} = {expr}")
        f = fmt_for(name)
        if f:
            lines.append(f"{T}{T}formatString: {f}")
        lines.append(f"{T}{T}displayFolder: {folder}")
        lines.append(f"{T}{T}lineageTag: {tag(table, 'm', name)}")
        lines.append("")
    for name, expr, dtype, f in CALC_COLUMNS.get(table, []):
        lines += [f"{T}column {q(name)} = {expr}", f"{T}{T}dataType: {dtype}", f"{T}{T}formatString: {f}",
                  f"{T}{T}lineageTag: {tag(table, 'cc', name)}", f"{T}{T}summarizeBy: none", ""]
    for col, dtype in columns:
        tmdl_type, _ = TYPES[dtype]
        lines.append(f"{T}column {q(col)}")
        lines.append(f"{T}{T}dataType: {tmdl_type}")
        if table == "dim_date" and col == "date":
            lines.append(f"{T}{T}isKey")
        if tmdl_type == "dateTime":
            lines.append(f"{T}{T}formatString: yyyy-mm-dd")
        if col in HIDDEN.get(table, set()):
            lines.append(f"{T}{T}isHidden")
        lines.append(f"{T}{T}lineageTag: {tag(table, 'c', col)}")
        numeric = tmdl_type in ("int64", "double") and not col.endswith("_key") and col not in (
            "year", "quarter", "month", "day_of_week", "order_item_id")
        lines.append(f"{T}{T}summarizeBy: {'sum' if numeric else 'none'}")
        lines.append(f"{T}{T}sourceColumn: {col}")
        if table == "dim_date" and col == "month_name":
            lines.append(f"{T}{T}sortByColumn: month")
        lines.append("")
    types = ", ".join('{"%s", %s}' % (c, TYPES[t][1]) for c, t in columns)
    lines += [
        f"{T}partition {q(table)} = m",
        f"{T}{T}mode: import",
        f"{T}{T}source =",
        f"{T * 4}let",
        f'{T * 4}    Folder = if Text.EndsWith(DataFolder, "\\") then DataFolder else DataFolder & "\\",',
        f'{T * 4}    Source = Parquet.Document(File.Contents(Folder & "{table}.parquet")),',
        f"{T * 4}    Typed = Table.TransformColumnTypes(Source, {{{types}}})",
        f"{T * 4}in",
        f"{T * 4}    Typed",
        "",
        f"{T}annotation PBI_ResultType = Table",
        "",
    ]
    return "\n".join(lines)


def write_model(schemas: dict, measures: dict):
    d = MODEL / "definition"
    (d / "tables").mkdir(parents=True)
    (d / "roles").mkdir()
    (MODEL / "definition.pbism").write_text(json.dumps({
        "$schema": "https://developer.microsoft.com/json-schemas/fabric/item/semanticModel/definitionProperties/1.0.0/schema.json",
        "version": "4.0",
        "settings": {},
    }, indent=2) + "\n")
    (d / "database.tmdl").write_text(f"database\n{T}compatibilityLevel: 1600\n")
    model = ["model Model", f"{T}culture: en-US", f"{T}defaultPowerBIDataSourceVersion: powerBI_V3",
             f"{T}sourceQueryCulture: en-US", f"{T}dataAccessOptions", f"{T}{T}legacyRedirects",
             f"{T}{T}returnErrorValuesAsNull", "",
             f'{T}annotation PBI_QueryOrder = {json.dumps(["DataFolder"] + TABLES)}', ""]
    model += [f"ref table {q(t)}" for t in TABLES]
    (d / "model.tmdl").write_text("\n".join(model) + "\n")
    (d / "expressions.tmdl").write_text(
        f'expression DataFolder = "{DEFAULT_FOLDER}" meta [IsParameterQuery=true, Type="Text", '
        f"IsParameterQueryRequired=true]\n{T}lineageTag: {tag('DataFolder')}\n\n"
        f"{T}annotation PBI_ResultType = Text\n")
    rel = []
    for ft, fc, tt, tc in RELATIONSHIPS:
        rel += [f"relationship {tag('rel', ft, fc)}", f"{T}fromColumn: {ft}.{fc}", f"{T}toColumn: {tt}.{tc}", ""]
    (d / "relationships.tmdl").write_text("\n".join(rel))
    for t in TABLES:
        ms = measures.get(t, []) + [(n, e, folder) for n, e, _, folder in EXTRA_MEASURES.get(t, [])]
        (d / "tables" / f"{t}.tmdl").write_text(table_tmdl(t, schemas[t], ms))
    for name, table, expr in ROLES:
        (d / "roles" / f"{name}.tmdl").write_text(
            f"role {q(name)}\n{T}modelPermission: read\n\n{T}tablePermission {table} = {expr}\n")


# ---------------- report (PBIR) ----------------
SCHEMA = "https://developer.microsoft.com/json-schemas/fabric/item/report"


def measure(entity, prop):
    return {"Measure": {"Expression": {"SourceRef": {"Entity": entity}}, "Property": prop}}


def column(entity, prop):
    return {"Column": {"Expression": {"SourceRef": {"Entity": entity}}, "Property": prop}}


def proj(field):
    kind = "Measure" if "Measure" in field else "Column"
    e = field[kind]["Expression"]["SourceRef"]["Entity"]
    p = field[kind]["Property"]
    return {"field": field, "queryRef": f"{e}.{p}", "nativeQueryRef": p}


def lit(v):
    return {"expr": {"Literal": {"Value": v}}}


def visual(name, vtype, x, y, w, h, roles, title=None, sort=None):
    v = {"visualType": vtype,
         "query": {"queryState": {role: {"projections": [proj(f) for f in fields]} for role, fields in roles.items()}},
         "drillFilterOtherVisuals": True}
    if sort:
        field, direction = sort
        v["query"]["sortDefinition"] = {"sort": [{"field": field, "direction": direction}], "isDefaultSort": True}
    if title:
        v["visualContainerObjects"] = {"title": [{"properties": {"show": lit("true"), "text": lit(f"'{title}'")}}]}
    return {"$schema": f"{SCHEMA}/definition/visualContainer/2.0.0/schema.json", "name": name,
            "position": {"x": x, "y": y, "z": 0, "width": w, "height": h}, "visual": v}


def cards(prefix, items, y=60):
    w, gap, x = 196, 12, 20
    out = []
    for i, (entity, m) in enumerate(items):
        out.append(visual(f"{prefix}card{i}", "card", x + i * (w + gap), y, w, 110, {"Values": [measure(entity, m)]}))
    return out


def region_slicer(prefix):
    v = visual(f"{prefix}slicer", "slicer", 1040, 4, 220, 50, {"Values": [column("dim_customer", "region")]})
    v["visual"]["objects"] = {"data": [{"properties": {"mode": lit("'Dropdown'")}}]}
    return v


O, I, C = "fct_orders", "fct_order_items", "dim_customer"
YM = column("dim_date", "year_month")
PAGES = [
    ("overview", "Executive overview", [
        region_slicer("ov"),
        *cards("ov", [(O, "GMV"), (O, "Orders"), (O, "Avg Order Value"), (O, "Active Customers"),
                      (O, "Late Delivery %"), (O, "Avg Review")]),
        visual("ovtrend", "lineChart", 20, 186, 1240, 250, {"Category": [YM], "Y": [measure(O, "GMV")]},
               "GMV by month", (YM, "Ascending")),
        visual("ovcat", "clusteredBarChart", 20, 448, 616, 260,
               {"Category": [column("dim_product", "category")], "Y": [measure(I, "Item GMV")]},
               "GMV by category", (measure(I, "Item GMV"), "Descending")),
        visual("ovstate", "clusteredBarChart", 644, 448, 616, 260,
               {"Category": [column(C, "state_code")], "Y": [measure(O, "GMV")]},
               "GMV by customer state", (measure(O, "GMV"), "Descending")),
    ]),
    ("delivery", "Delivery and reviews", [
        region_slicer("dl"),
        *cards("dl", [(O, "Late Delivery %"), (O, "Avg Delivery Days"), (O, "Avg Promised Days"),
                      (O, "Bad Review %"), (O, "Bad Reviews From Late Orders %"), (O, "Avg Review")]),
        visual("dltrend", "lineChart", 20, 186, 1240, 250, {"Category": [YM], "Y": [measure(O, "Late Delivery %")]},
               "Late deliveries by month", (YM, "Ascending")),
        visual("dlregion", "clusteredBarChart", 20, 448, 500, 260,
               {"Category": [column(C, "region")], "Y": [measure(O, "Late Delivery %")]},
               "Late deliveries by region", (measure(O, "Late Delivery %"), "Descending")),
        visual("dlstates", "tableEx", 532, 448, 728, 260,
               {"Values": [column(C, "state_code"), measure(O, "Orders"), measure(O, "Avg Delivery Days"),
                           measure(O, "Late Delivery %"), measure(O, "Avg Review")]},
               "Delivery by state", (measure(O, "Late Delivery %"), "Descending")),
    ]),
    ("sellers", "Sellers", [
        *cards("sl", [(I, "Active Sellers"), (I, "Item GMV"), (I, "Items Sold"), (I, "Item Late %"),
                      (I, "Item Avg Review")], y=20),
        visual("slscatter", "scatterChart", 20, 146, 560, 560,
               {"Category": [column("dim_seller", "seller_key")], "X": [measure(I, "Item Late %")],
                "Y": [measure(I, "Item Avg Review")], "Size": [measure(I, "Item GMV")]},
               "Seller late rate vs review score"),
        visual("sltable", "tableEx", 592, 146, 668, 560,
               {"Values": [column("dim_seller", "seller_key"), column("dim_seller", "state_code"),
                           measure(I, "Item GMV"), measure(I, "Items Sold"), measure(I, "Item Late %"),
                           measure(I, "Item Avg Review")]},
               "Seller scorecard", (measure(I, "Item GMV"), "Descending")),
    ]),
    ("customers", "Customers", [
        region_slicer("cu"),
        *cards("cu", [(O, "New Customers"), (O, "Repeat Order %"), (C, "Customers")]),
        visual("cutype", "donutChart", 20, 186, 400, 520,
               {"Category": [column(C, "customer_type")], "Y": [measure(C, "Customers")]},
               "One-time vs repeat customers"),
        visual("cucohort", "pivotTable", 432, 186, 828, 520,
               {"Rows": [column(C, "cohort_month")], "Columns": [column(O, "Months Since First")],
                "Values": [measure(O, "Active Customers")]},
               "Customers active N months after their first order"),
    ]),
]


def write_report():
    d = REPORT / "definition"
    (d / "pages").mkdir(parents=True)
    (REPORT / "definition.pbir").write_text(json.dumps({
        "$schema": f"{SCHEMA}/definitionProperties/2.0.0/schema.json",
        "version": "4.0",
        "datasetReference": {"byPath": {"path": f"../{NAME}.SemanticModel"}},
    }, indent=2) + "\n")
    (d / "version.json").write_text(json.dumps({
        "$schema": f"{SCHEMA}/definition/versionMetadata/1.0.0/schema.json", "version": "2.0.0"}, indent=2) + "\n")
    window_filter = {"filters": [{
        "name": "analysiswindow",
        "field": column("dim_date", "is_in_analysis_window"),
        "type": "Categorical",
        "filter": {"Version": 2, "From": [{"Name": "d", "Entity": "dim_date", "Type": 0}],
                   "Where": [{"Condition": {"In": {
                       "Expressions": [{"Column": {"Expression": {"SourceRef": {"Source": "d"}},
                                                   "Property": "is_in_analysis_window"}}],
                       "Values": [[{"Literal": {"Value": "true"}}]]}}}]},
    }]}
    (d / "report.json").write_text(json.dumps({
        "$schema": f"{SCHEMA}/definition/report/2.0.0/schema.json",
        "themeCollection": {},
        "filterConfig": window_filter,
    }, indent=2) + "\n")
    (d / "pages" / "pages.json").write_text(json.dumps({
        "$schema": f"{SCHEMA}/definition/pagesMetadata/1.0.0/schema.json",
        "pageOrder": [p[0] for p in PAGES], "activePageName": PAGES[0][0]}, indent=2) + "\n")
    for pid, title, visuals in PAGES:
        pd_ = d / "pages" / pid
        (pd_ / "visuals").mkdir(parents=True)
        (pd_ / "page.json").write_text(json.dumps({
            "$schema": f"{SCHEMA}/definition/page/2.0.0/schema.json",
            "name": pid, "displayName": title, "displayOption": "FitToPage", "height": 720, "width": 1280,
        }, indent=2) + "\n")
        for v in visuals:
            vd = pd_ / "visuals" / v["name"]
            vd.mkdir()
            (vd / "visual.json").write_text(json.dumps(v, indent=2) + "\n")
    (PBI / f"{NAME}.pbip").write_text(json.dumps({
        "$schema": "https://developer.microsoft.com/json-schemas/fabric/pbip/pbipProperties/1.0.0/schema.json",
        "version": "1.0", "artifacts": [{"report": {"path": f"{NAME}.Report"}}],
        "settings": {"enableAutoRecovery": True}}, indent=2) + "\n")


def main():
    for p in (MODEL, REPORT):
        shutil.rmtree(p, ignore_errors=True)
    schemas = {t: [(r[0], r[1]) for r in duckdb.sql(f"describe select * from '{PBI / 'data' / t}.parquet'").fetchall()]
               for t in TABLES}
    measures = parse_measures()
    write_model(schemas, measures)
    write_report()
    n = sum(len(v) for v in measures.values()) + sum(len(v) for v in EXTRA_MEASURES.values())
    print(f"wrote {NAME}.pbip: {len(TABLES)} tables, {len(RELATIONSHIPS)} relationships, {n} measures, "
          f"{len(ROLES)} role, {len(PAGES)} pages, {sum(len(p[2]) for p in PAGES)} visuals")


if __name__ == "__main__":
    main()
