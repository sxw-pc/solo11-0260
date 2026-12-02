# 集群审计事件封存与留置庭

本地云原生审计素材源：`capture` 接收合成 API 审计事件、追踪序列缺口与源冲突；`seal` 为对象形成不可改写的版本化证据链；`hold` 裁定保留期限、调查留置、披露和清理。Python 3.11+ 标准库、SQLite，不连接真实集群或日志平台，不存真实个人数据。

```sh
python -m auditcourt demo --db demo.sqlite
python -m auditcourt replay --db demo.sqlite
python -m unittest discover -s tests -v
```

每个入口均有 `fixtures/<入口>_normal.json` 与 `_failure.json`；`demo` 按业务顺序执行。所有写操作使用 IMMEDIATE 事务，事件 ID 按原文幂等，冲突拒绝。重放从空库逐条执行事件并比较所有业务表。封存只含封存时已收到的事件，缺口填补与冲突仲裁也按实际收到时间计算；补录产生新版本，旧披露仍固定原封存版。冲突的新摘要尚无可信原事件时不能被仲裁为已采纳。时间值是合成逻辑时刻，外部可信时间源与法律权限认证不在项目范围内。

### Local custody and collector coverage

Run `python -m auditcourt custody --db audit.sqlite --fixture fixtures/custody_coverage.json` to replay collection, testimony, sealing, and vault setup. `coverage attest` proves an enumerated window was received without known disputes. The `custody` entry opens vaults, deposits a sealed chain using its digest, lists stored copies, and releases copies subject to an active hold.

### Evidence feed and investigation follow-up

`python -m auditcourt feed --db feed.sqlite --fixture fixtures/followup_feed.json` exercises a bounded single-consumer feed and review tickets linked to accepted actions. Both modules replay from the event ledger.

### Synthetic control changes

`python -m auditcourt maintenance --db change.sqlite --fixture fixtures/maintenance_change.json` observes, approves, applies and independently verifies one bounded local configuration change. No real daemons or cluster APIs are accessed.

### Follow-up duty routing

`routing publish` adds an ordered rule version for one audit scope. The first
matching site/severity/signal combination determines a destination. `triage
open` persists an actual local ticket in that queue, bound to the version in
force at intake. Use `fixtures/routing_precedence.json` to exercise reordering.

### Signed merge of co-managed routing tables

The warehouse and heat-alarm teams co-manage one desk and circle overlapping
field regions, so replacing one ordered table lets a single ordering decide
the shared intersection. `routing_merge merge_enable` accepts a merge
application containing the old table, the proposed table, and each party's
signed grant (`region` = up to three explicit values per dimension, `source` =
`old`/`proposed`, plus an integer `priority` table that resolves overlaps).

The merge normalizes the signed regions onto a finite grid (each dimension's
explicit values plus one residual bucket for unlisted values), resolves every
grid point through the priority grants with the real first-match matcher, and
exhaustively synthesizes an ordered constant/`*` rule list that reproduces the
whole grid inside the shift terminal's budget of at most two explicit rows.
The verified rows are atomically published as the next `routing_versions`
row; tickets already opened stay frozen on their intake version, and
`triage open` routes real tickets from the merged table unchanged. If the
contract projection cannot fit two rows the whole enablement is blocked with
`merge_undeployable` and a recomputable certificate (enumerated lists checked,
zero solutions, the minimal three-row projection and per-row deletion
counterexamples); the old version keeps serving real intake.

`fixtures/routing_merge.json` exercises both contracts on one scope (safety
preserves the original west/critical priority so `west/critical/heat` stays
`pager` while `east/critical/heat` goes `manual`; the heat override sends all
heat to `manual` and keeps non-heat `west/critical` on `pager`), unlisted
values, the incompatible two-row conflict on `conflict_desk`, identical
application re-delivery, and replay.

```sh
python -B -m auditcourt routing_merge --db routing_merge.sqlite --fixture fixtures/routing_merge.json
python -B -m auditcourt replay --db routing_merge.sqlite
python -B -m unittest discover -s tests -v
```
