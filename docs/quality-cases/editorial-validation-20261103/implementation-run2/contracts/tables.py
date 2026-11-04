"""Source-bound table syntax. Parsed values do not establish metric semantics."""

from decimal import Decimal
from typing import Annotated, Literal

from pydantic import Field, model_validator

from sage_vllm_daily.contracts.editorial import EditorialIssue, SourceRef
from sage_vllm_daily.schemas import Contract
from sage_vllm_daily.schemas import NonEmptyText as Text


class NumericAtom(Contract):
    value: Annotated[Decimal, Field(allow_inf_nan=False)]
    unit: str | None
    raw: Text


class TableCell(Contract):
    cell_id: Text
    row: int = Field(ge=0)
    column: int = Field(ge=1)
    rowspan: int = Field(default=1, ge=1)
    colspan: int = Field(default=1, ge=1)
    is_header: bool = False
    line_start: int = Field(ge=1)
    line_end: int = Field(ge=1)
    raw_cell: str
    text: str
    header_path: list[str] = Field(default_factory=list)
    evidence: list[SourceRef] = Field(default_factory=list)


class TableRow(Contract):
    row: int = Field(ge=1)
    line_start: int = Field(ge=1)
    line_end: int = Field(ge=1)
    cells: list[TableCell]
    row_dimensions: dict[str, str] = Field(default_factory=dict)


class TableDocument(Contract):
    table_id: Text
    item_id: Text
    locator: Text
    format: Literal["markdown", "html"]
    document_version: Text
    group_ids: list[str]
    source_ids: list[str]
    line_start: int = Field(ge=1)
    line_end: int = Field(ge=1)
    heading_path: list[str] = Field(default_factory=list)
    column_paths: list[list[str]]
    header_cells: list[TableCell]
    rows: list[TableRow]
    caption: list[SourceRef] = Field(default_factory=list)
    notes: list[SourceRef] = Field(default_factory=list)
    evidence: list[SourceRef] = Field(default_factory=list)
    supported: bool = True


class TableObservation(Contract):
    cell_id: Text
    related_cell_ids: list[str] = Field(default_factory=list)
    table_id: Text
    item_id: Text
    row: int = Field(ge=1)
    column: int = Field(ge=1)
    label: Text
    header_path: list[str]
    row_dimensions: dict[str, str]
    raw_cell: str
    text: str
    kind: Literal["single", "interval", "sequence", "comparison", "ratio", "empty", "unparsed"]
    left: list[NumericAtom] = Field(default_factory=list)
    right: list[NumericAtom] = Field(default_factory=list)
    values: list[NumericAtom] = Field(default_factory=list)
    unit: str | None
    evidence: Annotated[list[SourceRef], Field(min_length=1)]
    semantic_status: Literal["unknown"] = "unknown"
    pairing: Literal["unknown"] = "unknown"

    @model_validator(mode="after")
    def value_shape(self):
        if self.kind == "comparison":
            if not self.left or not self.right or self.values:
                raise ValueError("comparisons require two nonempty sides, without scalar values")
        elif self.left or self.right:
            raise ValueError("only comparisons have left/right values")
        elif self.kind in {"single", "ratio"} and len(self.values) != 1:
            raise ValueError("single and ratio observations require one value")
        elif self.kind == "interval" and len(self.values) != 2:
            raise ValueError("interval observations require two endpoints")
        elif self.kind == "sequence" and len(self.values) < 2:
            raise ValueError("sequences require at least two values")
        elif self.kind in {"empty", "unparsed"} and self.values:
            raise ValueError("empty or unparsed observations cannot assert values")
        return self


class TableCompilation(Contract):
    tables: list[TableDocument] = Field(default_factory=list)
    observations: list[TableObservation] = Field(default_factory=list)
    issues: list[EditorialIssue] = Field(default_factory=list)
