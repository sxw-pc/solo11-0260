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

### Conditional commissioning

A commissioned setting uses the currently applied value of one control object to
choose a permitted setting for another. The command uses the ordinary maintenance
permit and adjustment record, and also records the exact input revision, chosen
branch and target in `commission_runs`. An independent maintenance inspector can
verify the actual change. Run `python -B -m auditcourt commission --fixture
fixtures/commission_timeline.json --db commission.sqlite` followed by
`python -B -m auditcourt replay --db commission.sqlite`.

### Evidence-backed commission undo

The undo of a wrong upstream `push` never edits the ledger: the push, the later
high-gear commission run, the actual device change and its independent reading
all remain. `auditcourt/undo.py` opens a case covering one upstream object and
one conditional target, and proceeds through three separate operations —
`file`/`approve`, `adjust`, `verify` — each re-checking frozen revisions and its
own maintenance authorization. If any affected item has moved or lacks an
independent authorization, the case writes no item at all and is sent back for
re-review; an old approval can never overwrite the real new value.

Two contracts are supported. `preserve` (production lead) only compensates the
upstream object back to the push's original `before` value and keeps the
verified target setting, retaining the old reading with the revision it came
from. `rule` (process lead) also re-applies the confirmed conditional rule to
the compensated upstream value and really moves the target, but the case stays
`adjusted` until a genuinely new independent field reading arrives: neither the
old reading nor a non-materialized `commission shadow` projection can certify
the new state. Run `python -B -m auditcourt undo --fixture
fixtures/commission_undo.json --db undo.sqlite` followed by
`python -B -m auditcourt replay --db undo.sqlite`.
