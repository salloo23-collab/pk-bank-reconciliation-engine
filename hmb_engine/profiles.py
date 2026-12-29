from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class BankProfile:
    profile_id: str
    bank_name: str
    gl_code: str
    currency: str
    account_label: str
    header_columns: tuple[str, ...] = ("Date", "Particulars", "Debit", "Credit", "Balance")
    amount_columns: tuple[str, ...] = ("Debit", "Credit", "Balance")
    header_anchor_column: str = "Debit"
    header_y_tolerance: float = 2.0
    line_y_tolerance: float = 2.5
    column_x_tolerance: float = 40.0
    amount_zone_buffer: float = 25.0
    max_wrap_distance: float = 28.0
    table_bottom_margin: float = 35.0
    footer_below_y: float | None = None
    date_pattern: str = r"^\d{2}-[A-Za-z]{3}-\d{4}$"
    date_format: str = "%d-%b-%Y"
    date_formats: tuple[str, ...] = ()
    inherit_date: bool = False
    row_anchor: str = "date"
    amount_prefix: str = ""
    empty_amount_placeholder: str | None = None
    debit_column: str = "Debit"
    credit_column: str = "Credit"
    balance_column: str = "Balance"
    signed_amount_column: str = ""
    balance_pattern: str | None = None
    skip_x_ranges: tuple[tuple[float, float], ...] = ()
    amount_zone_uses_right_edge: bool = False
    wrap_attachment: str = "nearest"
    amount_column_edges: dict[str, float] | None = None
    word_y_tolerance: float = 2.0
    label_value_next_line: bool = False
    closing_source: str = ""
    totals_line_pattern: str | None = None
    summary_labels: tuple[str, ...] = ()
    closing_available_label: str | None = None
    headerless_page_header_below: float | None = None
    amount_debit_markers: tuple[str, ...] = ()
    amount_credit_markers: tuple[str, ...] = ()
    opening_column_label: str | None = None
    closing_column_label: str | None = None
    amount_pattern: str = r"^\d{1,3}(?:,\d{3})*\.\d{2}$"
    opening_pattern: str = r"^Opening\s+Balance\s*:\s*(\S+)$"
    closing_pattern: str = r"^Closing\s+Balance\s*:\s*(\S+)$"
    totals_in_pattern: str | None = None
    totals_out_pattern: str | None = None
    carry_forward_pattern: str | None = None
    brought_forward_pattern: str | None = None
    row_start_keywords: tuple[str, ...] = (
        "EFT",
        "RAAST",
        "Switch",
        "ATM",
        "Purchase",
        "Flat Fee",
        "SOC",
        "WHT",
        "15%",
    )
    footer_patterns: tuple[str, ...] = (
        r"^Page\s+\d+\s+of\s+\d+\b",
        r"^Please report\b",
        r"^Fixed Deposit Balance\s*:",
        r"^which remain unresolved beyond\b",
        r"^This is a computer generated\b",
        r"^End of statement\b",
    )
    extract_narration_references: bool = False
    reference_pattern: str | None = None
    reference_type: str = ""
    reference_rule_id: str = ""
    reference_column: tuple[float, float] | None = None
    quoted_other_phrases: tuple[str, ...] = (
        "refund of",
        "reversal of",
        "reversed",
        "against",
        "for txn",
        "ref of",
        "returned",
    )
    spotcheck_threshold: int = 30
    spotcheck_size: int = 10
    ledger_reference_source_field: str = ""
    ledger_reference_rule_id: str = ""


BP_1 = BankProfile(
    profile_id="BP-1",
    bank_name="HMB",
    gl_code="1004",
    currency="PKR",
    account_label="BP-1-PKR",
)

BP_SYN = BankProfile(
    profile_id="BP-SYN",
    bank_name="SYNTHETIC",
    gl_code="1000",
    currency="PKR",
    account_label="BP-SYN-PKR",
    reference_column=(300.0, 348.0),
    amount_zone_buffer=10.0,
    reference_rule_id="SYN-STRUCTURED-REF",
)

BP_2 = BankProfile(
    profile_id="BP-2",
    bank_name="Bank Alfalah",
    gl_code="1003",
    currency="PKR",
    account_label="BP-2-PKR",
    header_columns=("Date", "Description", "Debit", "Credit", "Balance"),
    date_formats=("%d %b %Y",),
    line_y_tolerance=1.0,
    word_y_tolerance=1.0,
    max_wrap_distance=75.0,
    table_bottom_margin=20.0,
    skip_x_ranges=((280.0, 340.0),),
    amount_zone_uses_right_edge=True,
    wrap_attachment="above",
    opening_column_label="Opening Balance",
    closing_column_label="Closing Balance",
    footer_patterns=BankProfile.footer_patterns + (r"^Page\s+\d+$", r"^Please notify your branch"),
)

BP_3 = BankProfile(
    profile_id="BP-3",
    bank_name="Askari Bank",
    gl_code="1001",
    currency="PKR",
    account_label="BP-3-PKR",
    header_columns=("Date", "Particulars", "Amount", "Balance"),
    amount_columns=("Amount", "Balance"),
    header_anchor_column="Amount",
    row_anchor="amount",
    inherit_date=True,
    date_formats=("%d-%b-%Y",),
    amount_pattern=r"^\d{1,3}(?:,\d{3})*\.\d{2}(?:DB|CR)?$",
    balance_pattern=r"^-?\d{1,3}(?:,\d{3})*\.\d{2}(?:DB|CR)?$",
    signed_amount_column="Amount",
    amount_debit_markers=("DB",),
    amount_credit_markers=("CR",),
    skip_x_ranges=((280.0, 455.0),),
    amount_zone_uses_right_edge=True,
    wrap_attachment="above",
    word_y_tolerance=0.5,
    max_wrap_distance=70.0,
    opening_column_label="** Opening Balance **",
    closing_column_label="** Closing Balance **",
    totals_line_pattern=r"^TOTAL WITHDRAWALS (\d+) (\S+) TOTAL DEPOSITS (\d+) (\S+)$",
    summary_labels=("** Uncollected Fund **",),
    closing_available_label="** Closing Available Balance **",
    headerless_page_header_below=200.0,
    footer_patterns=BankProfile.footer_patterns + (r"^Page\s+\d+$", r"^Notice:"),
)

BP_4 = BankProfile(
    profile_id="BP-4",
    bank_name="Meezan Bank",
    gl_code="1002",
    currency="PKR",
    account_label="BP-4-PKR",
    header_columns=("Booking Date", "Description", "Credit", "Debit", "Available Balance"),
    amount_columns=("Credit", "Debit", "Available Balance"),
    balance_column="Available Balance",
    date_formats=("%d %b %Y",),
    amount_prefix="PKR",
    empty_amount_placeholder="-",
    amount_zone_uses_right_edge=True,
    amount_column_edges={"Credit": 395.0, "Debit": 440.0, "Available Balance": 535.0},
    wrap_attachment="above",
    max_wrap_distance=160.0,
    opening_column_label="Opening Balance",
    closing_column_label="Closing Balance",
    label_value_next_line=True,
    opening_pattern=r"^Opening Balance\s+(\S+)$",
    closing_pattern=r"^Closing Balance\s+(\S+)$",
    footer_patterns=BankProfile.footer_patterns + (r"^Page\s+\d+$",),
)

BP_5 = BankProfile(
    profile_id="BP-5",
    bank_name="Standard Chartered",
    gl_code="1005",
    currency="PKR",
    account_label="BP-5-PKR",
    header_columns=("Date", "Description", "Withdrawal", "Deposit", "Balance"),
    amount_columns=("Withdrawal", "Deposit", "Balance"),
    header_anchor_column="Withdrawal",
    debit_column="Withdrawal",
    credit_column="Deposit",
    date_formats=("%d%b%y",),
    opening_column_label="BALANCE B/F",
    closing_column_label="Closing Balance",
    footer_below_y=620.0,
    amount_zone_uses_right_edge=True,
    closing_source="last_row_balance",
    max_wrap_distance=45.0,
)

PROFILES: dict[str, BankProfile] = {
    BP_1.profile_id: BP_1,
    BP_SYN.profile_id: BP_SYN,
    BP_2.profile_id: BP_2,
    BP_3.profile_id: BP_3,
    BP_4.profile_id: BP_4,
    BP_5.profile_id: BP_5,
}

BANK_GL_CODES: frozenset[str] = frozenset({"1001", "1002", "1003", "1004", "1005"})


def get_profile(profile_id: str) -> BankProfile:
    try:
        return PROFILES[profile_id]
    except KeyError as exc:
        raise ValueError(f"Unknown bank profile: {profile_id}") from exc
