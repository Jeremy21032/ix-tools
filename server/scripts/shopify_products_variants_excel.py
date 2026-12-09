#!/usr/bin/env python3
"""
Exporta todos los productos y sus variantes desde Shopify Admin GraphQL a un Excel (.xlsx)
para el área comercial, incluyendo todos los metafields de cada variante y columnas IXC de shipping.

Requiere: pip install openpyxl

Variables de entorno: SHOPIFY_SHOP, SHOPIFY_ACCESS_TOKEN (o --shop / --token).

Uso:
  py -3 shopify_products_variants_excel.py --shop tu-tienda.myshopify.com --token shpat_xxx
  py -3 shopify_products_variants_excel.py -o catalogo.xlsx
  py -3 shopify_products_variants_excel.py --help
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any

_ROOT = str(Path(__file__).resolve().parent)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from shopify_list_variants import post_graphql, normalize_shop

# Mismo orden que shopify_update_ixc_shipping_metafields.py (namespace IXC)
IXC_SHIPPING_KEYS = [
    "shipping_LengthEach",
    "shipping_widthEach",
    "shipping_heightEach",
    "shipping_weightEach",
    "shipping_volumeEach",
]

METAFIELDS_FRAGMENT = """
              metafields(first: 50) {
                pageInfo {
                  hasNextPage
                  endCursor
                }
                edges {
                  node {
                    namespace
                    key
                    value
                    jsonValue
                    type
                  }
                }
              }
"""

VARIANT_METAFIELDS_PAGE_QUERY = """
query VariantMetafieldsPage($id: ID!, $cursor: String!) {
  productVariant(id: $id) {
    id
    metafields(first: 250, after: $cursor) {
      pageInfo {
        hasNextPage
        endCursor
      }
      edges {
        node {
          namespace
          key
          value
          jsonValue
          type
        }
      }
    }
  }
}
"""

PRODUCTS_PAGE_QUERY = """
query ProductsForExport($cursor: String) {
  products(first: 50, after: $cursor) {
    pageInfo {
      hasNextPage
    }
    edges {
      cursor
      node {
        id
        title
        handle
        status
        vendor
        productType
        variants(first: 250) {
          pageInfo {
            hasNextPage
            endCursor
          }
          edges {
            node {
              id
              title
              sku
              barcode
              price
              compareAtPrice
              inventoryQuantity
              selectedOptions {
                name
                value
              }
""" + METAFIELDS_FRAGMENT + """
            }
          }
        }
      }
    }
  }
}
"""

VARIANTS_PAGE_QUERY = """
query ProductVariantsPage($id: ID!, $cursor: String!) {
  product(id: $id) {
    id
    variants(first: 250, after: $cursor) {
      pageInfo {
        hasNextPage
        endCursor
      }
      edges {
        node {
          id
          title
          sku
          barcode
          price
          compareAtPrice
          inventoryQuantity
          selectedOptions {
            name
            value
          }
""" + METAFIELDS_FRAGMENT + """
        }
      }
    }
  }
}
"""

HEADERS_ES = [
    "ID producto",
    "Producto",
    "Handle",
    "Estado",
    "Vendor",
    "Tipo producto",
    "ID variante",
    "Título variante",
    "SKU",
    "Código de barras",
    "Opción 1",
    "Opción 2",
    "Opción 3",
    "Precio",
    "Precio comparación",
    "Inventario",
    "IXC shipping_LengthEach",
    "IXC shipping_widthEach",
    "IXC shipping_heightEach",
    "IXC shipping_weightEach",
    "IXC shipping_volumeEach",
    "Metafield inválido",
    "Errores metafield",
    "Todos los metafields (JSON)",
]

# Tipos Shopify cuyo value debe ser JSON parseable.
JSON_METAFIELD_TYPES = {
    "dimension",
    "weight",
    "volume",
    "money",
    "json",
    "rating",
    "color",
    "link",
    "rich_text_field",
}

# Metafields IXC de envío: siempre {"value": <número>, "unit": "<unidad>"}.
SHIPPING_STRUCTURE_KEYS = {
    "shipping_lengtheach",
    "shipping_widtheach",
    "shipping_heighteach",
    "shipping_weighteach",
    "shipping_volumeeach",
}

SMART_QUOTES = {
    "\u201c": '"',  # “
    "\u201d": '"',  # ”
    "\u2018": "'",  # ‘
    "\u2019": "'",  # ’
    "\u00ab": '"',  # «
    "\u00bb": '"',  # »
}


def metafield_nodes_from_block(block: dict[str, Any] | None) -> list[dict[str, Any]]:
    nodes: list[dict[str, Any]] = []
    for edge in (block or {}).get("edges") or []:
        if not isinstance(edge, dict):
            continue
        node = edge.get("node") or {}
        if node.get("key"):
            nodes.append(node)
    return nodes


def metafield_nodes(vnode: dict[str, Any]) -> list[dict[str, Any]]:
    return metafield_nodes_from_block(vnode.get("metafields") if isinstance(vnode, dict) else None)


def ixc_shipping_map(nodes: list[dict[str, Any]]) -> dict[str, str]:
    by_lower: dict[str, str] = {}
    for node in nodes:
        if str(node.get("namespace") or "") != "IXC":
            continue
        k = node.get("key")
        if k:
            by_lower[str(k).lower()] = node.get("value") if node.get("value") is not None else ""
    return {key: by_lower.get(key.lower(), "") for key in IXC_SHIPPING_KEYS}


def ixc_shipping_columns(m: dict[str, str]) -> list[Any]:
    return [m.get(key, "") for key in IXC_SHIPPING_KEYS]


def all_metafields_json(nodes: list[dict[str, Any]]) -> str:
    payload = []
    for n in nodes:
        item = {
            "namespace": n.get("namespace") or "",
            "key": n.get("key"),
            "type": n.get("type") or "",
            "value": n.get("value") if n.get("value") is not None else "",
        }
        if "jsonValue" in n:
            item["jsonValue"] = n.get("jsonValue")
        payload.append(item)
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")) if payload else ""


def _looks_like_json(value: str) -> bool:
    text = value.strip()
    return text.startswith("{") or text.startswith("[")


def _requires_json(metafield_type: str) -> bool:
    t = (metafield_type or "").strip().lower()
    if t in JSON_METAFIELD_TYPES:
        return True
    return t.startswith("list.") or t.startswith("json")


def _is_shipping_structure_key(key: str) -> bool:
    return str(key or "").strip().lower() in SHIPPING_STRUCTURE_KEYS


def _snippet(value: str, limit: int = 160) -> str:
    """Muestra el valor crudo; las comillas tipográficas salen como \\u201c / \\u201d."""
    visible = (
        value.replace("\u201c", "\\u201c")
        .replace("\u201d", "\\u201d")
        .replace("\u2018", "\\u2018")
        .replace("\u2019", "\\u2019")
        .replace("\u00ab", "\\u00ab")
        .replace("\u00bb", "\\u00bb")
    )
    return visible if len(visible) <= limit else visible[: limit - 3] + "..."


def _normalize_smart_quotes(value: str) -> tuple[str, bool]:
    changed = False
    out = []
    for ch in value:
        if ch in SMART_QUOTES:
            out.append(SMART_QUOTES[ch])
            changed = True
        else:
            out.append(ch)
    return "".join(out), changed


def _is_numeric_amount(amount: Any) -> bool:
    """Acepta número JSON o string con número válido (ej. \"4.62\")."""
    if isinstance(amount, bool):
        return False
    if isinstance(amount, (int, float)):
        return True
    if isinstance(amount, str):
        text = amount.strip().replace(",", ".")
        if not text:
            return False
        try:
            float(text)
            return True
        except ValueError:
            return False
    return False


def _validate_value_unit_object(label: str, parsed: Any, raw_value: str) -> str | None:
    """Estructura esperada: {"value": número|string numérico, "unit": "<string>"}."""
    if not isinstance(parsed, dict):
        return f"{label}: debe ser objeto JSON {{\"value\":número,\"unit\":\"...\"}} | valor={_snippet(raw_value)}"
    missing = [k for k in ("value", "unit") if k not in parsed]
    if missing:
        return f"{label}: faltan campos {', '.join(missing)} | valor={_snippet(raw_value)}"
    amount = parsed.get("value")
    unit = parsed.get("unit")
    if not _is_numeric_amount(amount):
        return (
            f"{label}: 'value' debe ser numérico | "
            f"recibido={amount!r} | valor={_snippet(raw_value)}"
        )
    if not isinstance(unit, str) or not unit.strip():
        return f"{label}: 'unit' debe ser texto no vacío | valor={_snippet(raw_value)}"
    return None


def _parse_metafield_json(node: dict[str, Any], value: str) -> tuple[Any | None, str | None]:
    """
    Usa jsonValue de Shopify si existe (lo que el admin pudo parsear).
    Si no, intenta parsear el value crudo y, si falla, el value con comillas ASCII.
    """
    if "jsonValue" in node and node.get("jsonValue") is not None:
        return node.get("jsonValue"), None

    try:
        return json.loads(value), None
    except json.JSONDecodeError:
        pass

    normalized, had_smart = _normalize_smart_quotes(value)
    if had_smart:
        try:
            return json.loads(normalized), None
        except json.JSONDecodeError as exc:
            return None, (
                f"JSON inválido / comillas tipográficas "
                f"(\\u201c \\u201d) ({exc.msg}) | valor={_snippet(value)}"
            )

    try:
        json.loads(value)
    except json.JSONDecodeError as exc:
        return None, f"JSON inválido ({exc.msg}) | valor={_snippet(value)}"
    return None, f"JSON inválido | valor={_snippet(value)}"


def validate_metafield(node: dict[str, Any]) -> str | None:
    """Valida cada metafield contra la estructura esperada; el Excel sigue mostrando value crudo."""
    ns = str(node.get("namespace") or "")
    key = str(node.get("key") or "")
    mtype = str(node.get("type") or "")
    raw = node.get("value")
    if raw is None:
        return None
    value = str(raw)
    if not value.strip():
        return None

    label = f"{ns}.{key}" if ns else key
    shipping_key = _is_shipping_structure_key(key)
    needs_json = shipping_key or _requires_json(mtype) or _looks_like_json(value)
    if not needs_json:
        return None

    # Shopify no pudo parsear un metafield JSON → el value crudo está mal (comillas raras, etc.).
    if _requires_json(mtype) and "jsonValue" in node and node.get("jsonValue") is None:
        return (
            f"{label}: Shopify no pudo parsear el JSON (jsonValue=null; "
            f"suele ser por comillas tipográficas o JSON roto) | valor={_snippet(value)}"
        )

    parsed, parse_error = _parse_metafield_json(node, value)
    if parse_error:
        return f"{label}: {parse_error}"
    if parsed is None:
        return f"{label}: JSON inválido | valor={_snippet(value)}"

    t = mtype.strip().lower()
    needs_value_unit = shipping_key or t in {"dimension", "weight", "volume"}
    if needs_value_unit:
        return _validate_value_unit_object(label, parsed, value)

    if t == "json" and isinstance(parsed, dict) and ("value" in parsed or "unit" in parsed):
        return _validate_value_unit_object(label, parsed, value)

    return None


def metafield_error_columns(nodes: list[dict[str, Any]]) -> tuple[str, str]:
    """Revisa TODOS los metafields de la variante y junta un error por cada uno malo."""
    errors = []
    for node in nodes:
        msg = validate_metafield(node)
        if msg:
            errors.append(msg)
    if not errors:
        return "", ""
    return "SI", " || ".join(errors)


def gid_numeric(gid: str | None) -> str:
    if not gid or not isinstance(gid, str):
        return ""
    m = re.search(r"/(\d+)\s*$", gid)
    return m.group(1) if m else gid


def variant_to_row(product: dict[str, Any], vnode: dict[str, Any]) -> list[Any]:
    opts = vnode.get("selectedOptions") or []
    ovals: list[str | None] = [None, None, None]
    for i, o in enumerate(opts[:3]):
        if isinstance(o, dict):
            ovals[i] = o.get("value")

    inv = vnode.get("inventoryQuantity")
    if inv is None:
        inv_str = ""
    else:
        inv_str = int(inv) if isinstance(inv, (int, float)) else str(inv)

    mnodes = metafield_nodes(vnode)
    ixm = ixc_shipping_map(mnodes)
    invalid_flag, invalid_detail = metafield_error_columns(mnodes)

    return [
        gid_numeric(product.get("id")),
        product.get("title") or "",
        product.get("handle") or "",
        str(product.get("status") or ""),
        product.get("vendor") or "",
        product.get("productType") or "",
        gid_numeric(vnode.get("id")),
        vnode.get("title") or "",
        vnode.get("sku") or "",
        vnode.get("barcode") or "",
        ovals[0] or "",
        ovals[1] or "",
        ovals[2] or "",
        vnode.get("price") or "",
        vnode.get("compareAtPrice") or "",
        inv_str,
        *ixc_shipping_columns(ixm),
        invalid_flag,
        invalid_detail,
        all_metafields_json(mnodes),
    ]


def collect_variant_nodes(payload: dict[str, Any]) -> list[dict[str, Any]]:
    data = payload.get("data") or {}
    root = data.get("product")
    if not root:
        return []
    var_block = root.get("variants") or {}
    edges = var_block.get("edges") or []
    return [e.get("node") or {} for e in edges if isinstance(e, dict)]


def fetch_all_variant_nodes_for_product(
    conn: http.client.HTTPSConnection,
    api_version: str,
    token: str,
    product_id: str,
    first_block: dict[str, Any],
) -> list[dict[str, Any]]:
    """Primera página ya en first_block['variants']; pide el resto si hace falta."""
    variants_root = first_block.get("variants") or {}
    nodes: list[dict[str, Any]] = []
    edges = variants_root.get("edges") or []
    nodes.extend(e.get("node") or {} for e in edges if isinstance(e, dict))

    pinfo = variants_root.get("pageInfo") or {}
    vcursor = pinfo.get("endCursor")
    while pinfo.get("hasNextPage") and vcursor:
        time.sleep(0.15)
        resp = post_graphql(
            conn,
            api_version,
            token,
            VARIANTS_PAGE_QUERY,
            {"id": product_id, "cursor": vcursor},
        )
        if resp.get("errors"):
            raise RuntimeError(json.dumps(resp["errors"], indent=2))
        chunk = collect_variant_nodes(resp)
        if not chunk:
            break
        nodes.extend(chunk)
        data = resp.get("data") or {}
        prod = data.get("product") or {}
        vroot = prod.get("variants") or {}
        pinfo = vroot.get("pageInfo") or {}
        vcursor = pinfo.get("endCursor")

    for vnode in nodes:
        ensure_all_variant_metafields(conn, api_version, token, vnode)

    return nodes


def ensure_all_variant_metafields(
    conn: http.client.HTTPSConnection,
    api_version: str,
    token: str,
    vnode: dict[str, Any],
) -> None:
    """Une páginas extra de metafields en vnode['metafields']['edges']."""
    variant_id = vnode.get("id")
    block = vnode.get("metafields") if isinstance(vnode.get("metafields"), dict) else {}
    if not block:
        vnode["metafields"] = {"edges": [], "pageInfo": {}}
        return

    pinfo = block.get("pageInfo") or {}
    cursor = pinfo.get("endCursor")
    edges = list(block.get("edges") or [])

    while variant_id and pinfo.get("hasNextPage") and cursor:
        time.sleep(0.1)
        resp = post_graphql(
            conn,
            api_version,
            token,
            VARIANT_METAFIELDS_PAGE_QUERY,
            {"id": variant_id, "cursor": cursor},
        )
        if resp.get("errors"):
            raise RuntimeError(json.dumps(resp["errors"], indent=2))
        data = resp.get("data") or {}
        pv = data.get("productVariant") or {}
        nxt = pv.get("metafields") or {}
        extra = nxt.get("edges") or []
        if not extra:
            break
        edges.extend(extra)
        pinfo = nxt.get("pageInfo") or {}
        cursor = pinfo.get("endCursor")

    vnode["metafields"] = {"edges": edges, "pageInfo": pinfo}


def iter_product_variant_rows(
    shop: str,
    token: str,
    api_version: str,
    page_delay: float,
) -> list[list[Any]]:
    host = normalize_shop(shop)
    rows: list[list[Any]] = []
    cursor: str | None = None
    has_next = True

    conn = http.client.HTTPSConnection(host, timeout=180)
    try:
        page = 0
        while has_next:
            page += 1
            if page > 1 and page_delay > 0:
                time.sleep(page_delay)

            payload = post_graphql(conn, api_version, token, PRODUCTS_PAGE_QUERY, {"cursor": cursor})
            if payload.get("errors"):
                raise RuntimeError(json.dumps(payload["errors"], indent=2))

            data = payload.get("data") or {}
            products = data.get("products") or {}
            edges = products.get("edges") or []

            for edge in edges:
                product = (edge.get("node") or {}) if isinstance(edge, dict) else {}
                pid = product.get("id")
                if not pid:
                    continue

                variant_nodes = fetch_all_variant_nodes_for_product(
                    conn, api_version, token, pid, product
                )
                if not variant_nodes:
                    rows.append(variant_to_row(product, {}))
                    continue
                for vnode in variant_nodes:
                    rows.append(variant_to_row(product, vnode))

            pinfo = products.get("pageInfo") or {}
            has_next = bool(pinfo.get("hasNextPage"))
            cursor = edges[-1].get("cursor") if edges else None
            if has_next and not cursor:
                raise RuntimeError("products: hasNextPage sin cursor")
            print(f"Página productos {page}, filas acumuladas: {len(rows)}", flush=True)
    finally:
        conn.close()

    return rows


def write_xlsx(path: Path, headers: list[str], rows: list[list[Any]]) -> None:
    try:
        from openpyxl import Workbook
        from openpyxl.utils import get_column_letter
    except ImportError as e:
        raise SystemExit(
            "Falta openpyxl. Instale con: py -3 -m pip install openpyxl\n" + str(e)
        ) from e

    from openpyxl.styles import PatternFill

    wb = Workbook()
    ws = wb.active
    ws.title = "Variantes"
    ws.append(headers)
    for r in rows:
        ws.append(list(r))

    ws.freeze_panes = "A2"
    last_row = max(1, len(rows) + 1)
    ws.auto_filter.ref = f"A1:{get_column_letter(len(headers))}{last_row}"

    # Forzar texto en columnas de metafields para que Excel no “corrija” comillas.
    text_headers = {
        "IXC shipping_LengthEach",
        "IXC shipping_widthEach",
        "IXC shipping_heightEach",
        "IXC shipping_weightEach",
        "IXC shipping_volumeEach",
        "Errores metafield",
        "Todos los metafields (JSON)",
    }
    text_cols = [headers.index(h) + 1 for h in text_headers if h in headers]
    for row_idx in range(2, last_row + 1):
        for col_idx in text_cols:
            cell = ws.cell(row=row_idx, column=col_idx)
            if cell.value is None:
                continue
            cell.number_format = "@"
            cell.value = str(cell.value)

    try:
        invalid_col = headers.index("Metafield inválido") + 1
    except ValueError:
        invalid_col = None
    error_fill = PatternFill(start_color="FFC7CE", end_color="FFC7CE", fill_type="solid")
    if invalid_col is not None:
        for row_idx in range(2, last_row + 1):
            cell = ws.cell(row=row_idx, column=invalid_col)
            if str(cell.value or "").strip().upper() == "SI":
                for col_idx in range(1, len(headers) + 1):
                    ws.cell(row=row_idx, column=col_idx).fill = error_fill

    widths = (
        14,
        36,
        22,
        12,
        18,
        22,
        14,
        28,
        18,
        18,
        14,
        14,
        14,
        12,
        18,
        10,
        22,
        22,
        22,
        22,
        22,
        14,
        48,
        40,
    )
    for i in range(1, len(headers) + 1):
        w = widths[i - 1] if i <= len(widths) else 18
        ws.column_dimensions[get_column_letter(i)].width = w

    path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(path)


def main() -> int:
    p = argparse.ArgumentParser(
        description="Exporta productos y variantes Shopify a Excel (.xlsx)."
    )
    p.add_argument("--shop", default=os.environ.get("SHOPIFY_SHOP", ""))
    p.add_argument("--token", default=os.environ.get("SHOPIFY_ACCESS_TOKEN", ""))
    p.add_argument("--api-version", default="2024-01")
    p.add_argument(
        "-o",
        "--output",
        type=Path,
        default=Path(__file__).resolve().parent / "shopify_catalogo_variantes.xlsx",
        help="Ruta del .xlsx de salida",
    )
    p.add_argument(
        "--page-delay",
        type=float,
        default=0.25,
        help="Pausa en segundos entre páginas de productos (rate limit)",
    )
    args = p.parse_args()

    if not args.shop or not args.token:
        print("Faltan --shop / --token o variables de entorno.", file=sys.stderr)
        return 1

    try:
        rows = iter_product_variant_rows(args.shop, args.token, args.api_version, args.page_delay)
    except (OSError, RuntimeError, json.JSONDecodeError) as e:
        print(e, file=sys.stderr)
        return 1

    write_xlsx(args.output, HEADERS_ES, rows)
    print(f"Listo: {len(rows)} filas de variantes -> {args.output.resolve()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
