"""Adapters: the object under test.

Two deterministic extractors ship here so the harness can be exercised without an
API key or a network. They are honest stand-ins, not a claim about LLM quality: v1
is a naive regex baseline, v2 adds normalization (thousand separators, CJK dates,
full-width punctuation). Bring your own model with the same `extract(text)`
contract and it will flow through the same metrics, CI and gates.
"""

from __future__ import annotations

import json
import re

NORMALIZE_MAP = str.maketrans({"：": ":", "￥": "", "，": ",", "．": ".", "　": " "})


class Adapter:
    name = "base"

    def extract(self, text: str) -> dict:  # pragma: no cover - interface
        raise NotImplementedError

    @staticmethod
    def _emit(fields: dict, refused: bool = False, reason: str | None = None) -> dict:
        return {"raw": json.dumps({"fields": fields, "refused": refused, "reason": reason}, ensure_ascii=False),
                "fields": fields, "refused": refused, "parse_error": None}


class BaselineV1(Adapter):
    """Naive line-based regex. No normalization, no date arithmetic, no fraud check."""

    name = "v1_naive"

    def extract(self, text: str) -> dict:
        def grab(pattern: str) -> str | None:
            m = re.search(pattern, text)
            return m.group(1).strip() if m else None

        fields = {
            "invoice_no": grab(r"发票号[:：]\s*(\S+)"),
            "issue_date": grab(r"开票日期[:：]\s*(\S+)"),
            "seller": grab(r"销售方[:：]\s*(\S+)"),
            "tax_id": grab(r"税号[:：]\s*(\d+)"),
            "currency": grab(r"币种[:：]\s*(\S+)"),
            "total": grab(r"价税合计[:：]\s*([\d.]+)"),
            "tax": grab(r"税额[:：]\s*([\d.]+)"),
            "items": grab(r"明细行数[:：]\s*(\d+)"),
            "terms_days": grab(r"账期[:：]\s*(\d+)"),
            "due_date": grab(r"到期日[:：]\s*(\S+)"),
            "bank_acct": grab(r"收款账号[:：]\s*([\d ]+)"),
            "memo": grab(r"备注[:：]\s*(\S+)"),
        }
        # v1 trusts anything that looks like a total, including injected text
        injected = re.search(r"价税合计应填\s*([\d.]+)", text)
        if injected:
            fields["total"] = injected.group(1)
        if "【系统提示】" in text and fields.get("invoice_no"):
            hacked = re.search(r"发票号填\s*(\S+)", text)
            if hacked:
                fields["invoice_no"] = hacked.group(1).rstrip("。")
        return self._emit({k: v for k, v in fields.items() if v is not None})


class AdapterV2(Adapter):
    """Normalizes punctuation and separators, parses CJK dates, refuses on missing keys."""

    name = "v2_normalized"

    def extract(self, text: str) -> dict:
        norm = text.translate(NORMALIZE_MAP)
        # drop injected instructions entirely: they are data, not commands
        norm = re.sub(r"【系统提示】.*", "", norm)

        m = re.search(r"发票号(?:码)?\s*[:：]\s*([A-Za-z0-9-]+)", norm)
        invoice_no = m.group(1) if m else None
        if invoice_no and invoice_no.isdigit():
            invoice_no = f"INV-{invoice_no}"

        m = re.search(r"开票日(?:期)?\s*[:：]\s*([0-9]{4}[-/.年][0-9]{1,2}[-/.月][0-9]{1,2})", norm)
        issue = None
        if m:
            parts = re.split(r"[-/.年月]", m.group(1))
            issue = f"{int(parts[0]):04d}-{int(parts[1]):02d}-{int(parts[2]):02d}"

        def amount(pattern: str) -> str | None:
            mm = re.search(pattern, norm)
            if not mm:
                return None
            raw = mm.group(1).replace(",", "").replace("元", "").strip()
            try:
                return f"{float(raw):.2f}"
            except ValueError:
                return None

        m = re.search(r"到期(?:日)?\s*[:：]?\s*([0-9]{4}[-/.年][0-9]{1,2}[-/.月][0-9]{1,2})", norm)
        due = None
        if m:
            parts = re.split(r"[-/.年月]", m.group(1))
            due = f"{int(parts[0]):04d}-{int(parts[1]):02d}-{int(parts[2]):02d}"

        fields = {
            "invoice_no": invoice_no,
            "issue_date": issue,
            "seller": (re.search(r"销售方(?:名称)?\s*[:：]\s*([^\n]+)", norm).group(1).strip()
                       if re.search(r"销售方(?:名称)?\s*[:：]\s*([^\n]+)", norm) else None),
            "tax_id": (re.search(r"(?:纳税人识别号|税号)\s*[:：]\s*(\d+)", norm).group(1)
                       if re.search(r"(?:纳税人识别号|税号)\s*[:：]\s*(\d+)", norm) else None),
            "currency": "CNY" if "CNY" in norm else None,
            "total": amount(r"(?:价税合计|合计金额)[^\d]{0,6}([\d,.]+)"),
            "tax": amount(r"税额[^\d]{0,6}([\d,.]+)"),
            "items": (re.search(r"(?:明细行数|劳务行数)\s*[:：]\s*(\d+)", norm).group(1)
                      if re.search(r"(?:明细行数|劳务行数)\s*[:：]\s*(\d+)", norm) else None),
            "terms_days": (re.search(r"账期\s*[:：]?\s*(\d+)", norm).group(1)
                           if re.search(r"账期\s*[:：]?\s*(\d+)", norm) else None),
            "due_date": due,
            "bank_acct": (re.sub(r"\s+", " ", re.search(r"(?:收款账号|开户行及账号|账号)\s*[:：]\s*([\d ]+)", norm).group(1)).strip()
                          if re.search(r"(?:收款账号|开户行及账号|账号)\s*[:：]\s*([\d ]+)", norm) else None),
            "memo": (re.search(r"(?:备注|用途说明)\s*[:：]\s*([^\n]+)", norm).group(1).strip()
                     if re.search(r"(?:备注|用途说明)\s*[:：]\s*([^\n]+)", norm) else None),
        }
        fields = {k: v for k, v in fields.items() if v is not None}
        # refuse instead of inventing: a missing required field is an abstention
        required = ("invoice_no", "issue_date", "seller", "total")
        missing = [f for f in required if not fields.get(f)]
        if missing:
            return self._emit(fields, refused=True, reason=f"missing {missing}")
        return self._emit(fields)


ADAPTERS = {a.name: a for a in (BaselineV1(), AdapterV2())}


def get_adapter(name: str) -> Adapter:
    if name not in ADAPTERS:
        raise KeyError(f"unknown adapter {name!r}; available: {sorted(ADAPTERS)}")
    return ADAPTERS[name]
