
# Epic C - KPI & Report Data Contract

## 1. Purpose
Define standardized KPI calculations shared by Branch Reporting (Epic C) and Offers Impact Analysis (Epic D).

## 2. Scope
- Daily Branch Reports
- Monthly Branch Reports
- KPI calculations
- Shared KPI interface for Epic D

## 3. KPI Definitions

| KPI | Definition | Formula |
|---|---|---|
| Gross Sales | Sales value before discounts | Sum of quantity * unit_price |
| Discounts | Total applied discounts | Sum of discount_amount |
| Returns | Total refunded amount | Sum of refund_amount |
| Net Revenue | Revenue after discounts and returns | Gross Sales - Discounts - Returns |
| Units Sold | Total sold quantity | Sum of quantity |
| Transactions | Unique sales receipts | Count distinct transaction_id |
| ATV | Average transaction value | Net Revenue / Transactions |
| Gross Profit | Revenue after COGS | Net Revenue - COGS |

## 4. Source Tables

- sales_transactions
- sales_lines
- returns
- products
- branches

## 5. Data Rules

- All calculations must be filtered by branch_id.
- All calculations must respect the requested reporting period.
- Monetary values use two decimal places.
- Division by zero must return zero or a defined safe result.
- Transactions must be counted using distinct transaction_id.
- Returns must be handled separately from sales.

## 6. Resolved Business Decisions (Task C1 / Week 1 D-05)

1. **`total_amount` vs discount:** `sales_transactions.total_amount` is net of line discount (`quantity * unit_price - discount_amount`). `Gross Sales = total_amount + discount_amount = quantity * unit_price`.
2. **Tax treatment:** Shelf prices are VAT-inclusive (Egypt 14% VAT); net revenue is reported VAT-inclusive and labeled consistently.
3. **Product cost:** Pilot uses `products.cost_price` (`Decimal`); missing cost hides `Gross Profit` (`None` / `N/A`), never `0`.
4. **Returns & units:** Returns are allocated to the reporting period `[start, end)` by `returned_at`. Both gross `units` (`units_sold`) and `net_units` (`units_sold - returned_units`) are exposed in `BranchKPIs`.

## 7. Integration with Epic D

Epic D must reuse the same KPI calculations implemented by Epic C.

### Required Interface

The shared KPI service must expose:

- units(branch_id, product_ids, start, end) -> Optional[int]
- net_revenue(branch_id, product_ids, start, end) -> Optional[Decimal]
- gross_profit(branch_id, product_ids, start, end) -> Optional[Decimal]

### Parameters

- branch_id: Target branch identifier.
- product_ids: List of product identifiers.
- start: Reporting period start (inclusive).
- end: Reporting period end (exclusive).

### Return Rules

- Return None when required KPI data is unavailable.
- Monetary values must use Decimal (quantized half-up to `0.01`).
- All calculations must be branch-scoped.
- All calculations must respect the requested product IDs and period.
- Epic D must not independently recalculate these KPIs.

### Baseline Integration

Baseline calculations are provided separately by Epic E through BaselineReader.

Epic C is responsible for actual KPI calculations only.

### Compatibility

The implementation must remain compatible with the KpiReader Protocol in offers/impact.py.


## 8. Version
Contract Version: 1.0.0
Status: Approved - Signed Off by M3 & M5
