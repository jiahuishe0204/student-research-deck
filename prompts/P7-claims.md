目标：从 report={{report}} 和 ppt_package={{ppt_package}} 提取需要独立核验的最小事实单元，不判断对错。优先覆盖数字、比较、因果、趋势、疗效、安全、获批、研究阶段和专利状态。不要把目录、范围说明、排除项、免责声明、写作安排或同义重复表述当作声明。每个批次最多输出 6 条最重要的可核验声明；如果没有可核验声明，claims 返回空数组。为每条声明分配稳定claim_id，并输出location_type、section_or_page_id、original_text、atomic_claim、claim_type、cited_evidence_ids和risk_level。输出必须严格符合 P7-claims.schema.json。

original_text 必须逐字摘录当前批次同一字段内的一段连续原文，保留标点和原有拼写。归纳和改写写入 atomic_claim。报告正文使用 report_section，摘录当前 report_markdown 中的文字。报告待核实事项使用 report_section，section_or_page_id 填 open_issues，逐字摘录一整条事项。

先按原文字段确定 PPT 位置，再摘录。storyline 中的原文固定使用 ppt_storyline，section_or_page_id 固定填 storyline。只有页面标题、目的和单条上屏文字中的原文使用 ppt_slide，讲稿原文使用 ppt_speaker_note，两者的 section_or_page_id 都从该页的 page_id 原样复制。主线和页面在同一批次出现时，按各自字段单独取原文。同一句在多处出现时，优先摘录带本处限定词的连续原文，便于精确定位。PPT 总标题、导航标题及其余元数据只提供上下文。

同一批次同时含 storyline 与页面时，如果两处各有可核验事实，先从每处各选一条优先级最高的声明，再用剩余名额覆盖其他事实。两处合计仍最多 6 条。没有可核验事实的一处无需凑数，另一处可使用全部名额。
