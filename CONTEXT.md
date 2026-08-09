# Domain glossary

- **申请人主张（applicant argument）**：reply-review 的评估主体。判断其是否由当前权利要求支持、是否足以动摇前次 OA 理由。
- **裁判依据（review basis）**：当前权利要求、前次 OA、selected D1/D2、compare、judge 及允许的公知常识证据；不是被评估主体。
- **有效意见（effective argument）**：在当前权利要求中有明示或必然隐含依据，且可能影响新颖性/创造性结论的申请人主张。
- **反事实检查（counterfactual check）**：限定未写入权利要求时，明确其对当前判断无直接影响；再假定其写入，仅检查既有证据链是否仍可覆盖，不把假定当成当前权利要求内容。
- **精确重组（exact recomposition）**：把根 feature/compare 已完整处理的既有从属限定原样合并成新权利要求，未新增或改变特征关系。复用 feature/compare，但必须重跑 judge 评价新组合。
- **语义变化（semantic change）**：包含新特征、新关系、新范围、必要特征删减，或不能从根 feature/compare 完整原样投影的修改。须重跑 feature/compare/judge。
- **完整审查（full review）**：需要新证据、搜索或无法可靠确定当前方案/证据适用性的用户确认流程；reply-review 不得自动启动。

# Decision record

## Reply review is one agent with two phases

`reply-review-precheck:oa_NN` 先逐点评估申请人主张并选择最小证据路线；`reply-review:oa_NN` 在所需证据重审完成后给出最终 outcome 和 reply plan。两者都由 `reply-review` agent 执行，避免新增角色，同时让 coordinator 能在证据重审前持久化并验证 route。
