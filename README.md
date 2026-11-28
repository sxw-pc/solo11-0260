# 集群审计事件封存与留置庭

本地云原生审计素材源：`capture` 接收合成 API 审计事件、追踪序列缺口与源冲突；`seal` 为对象形成不可改写的版本化证据链；`hold` 裁定保留期限、调查留置、披露和清理。Python 3.11+ 标准库、SQLite，不连接真实集群或日志平台，不存真实个人数据。

```sh
python -m auditcourt demo --db demo.sqlite
python -m auditcourt replay --db demo.sqlite
python -m unittest discover -s tests -v
```

每个入口均有 `fixtures/<入口>_normal.json` 与 `_failure.json`；`demo` 按业务顺序执行。所有写操作使用 IMMEDIATE 事务，事件 ID 按原文幂等，冲突拒绝。重放从空库逐条执行事件并比较所有业务表。封存只含封存时已收到的事件，缺口填补与冲突仲裁也按实际收到时间计算；补录产生新版本，旧披露仍固定原封存版。冲突的新摘要尚无可信原事件时不能被仲裁为已采纳。时间值是合成逻辑时刻，外部可信时间源与法律权限认证不在项目范围内。

### Local publication-read receipt

`python -B -m auditcourt readcheck --db readcheck.sqlite --fixture fixtures/readcheck_local.json`
submits captured display observations and returns a receipt after all required clients observed the
expected display. A route version map records which backing revisions the simulator instruments at
each read. The original receipt is about the displayed value only. It makes no claim about route
identity and never issues a publication ticket; `assess_display` and an `assess` without a contract
keep that behaviour, and `receipt` still loads it by event id.

`fixtures/readcheck_contracts.json` exercises the two signed release contracts. A `site` contract is
the full-site publication contract: both clients share one blue-to-green switch, the actual fence `f`
is only known to lie in an allowed window, and `t < f` reads blue while `t >= f` reads green. A site
assessment rebuilds every seat's feasible fences from its actually recorded reads and requires every
permitted fence to be covered, not just one common axis. A `trial` contract is the isolated trial:
each seat's route is fixed before its read request and serves only the named reads; a pass issues one
restricted ticket per seat and never a site ticket. Only captured shared-axis routing receipts
(`scope: shared`) narrow the fence window; isolated trial pins do not. A blue receipt at `t` proves
`f > t`, a green receipt proves `f <= t`, and contradictory shared receipts block signing. Tickets
are persisted with their passing assessment and `receipt` returns the conclusion and evidence as they
stood at issue time; later observations are realised by a new assessment.
