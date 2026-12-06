# V5-BLE 概率模型开发集发布

`shared` 使用冻结的因果位置网格和同秒共同传播效应。在 6 月 26 日的七个开发任务上，任务等权 5 米成功率为 96.4602542457%，CEP90 为 3.8765903705 米。`base` 使用相同网格及位置递推，省去同秒共同相关项。该发布记录开发集结果。[数学规格](MODEL_SPEC.md) · [研究报告](RESEARCH_REPORT.md) · [冻结设置及源码哈希](run-lock.json)

## 公开复核

在仓库根目录运行：

```powershell
python -m ble_mobile_real.probability_public_review review --output ble_mobile_real/runs/v5-ble-probability-001
python -m pytest -q ble_mobile_real/test_probability_estimator.py ble_mobile_real/test_probability_likelihood.py ble_mobile_real/test_probability_math.py
```

公开复核器读取派生误差、输出标志、区域核验量及任务级包预测分数，核对锁定源码，复算 10 种方法的主要指标和已登记的 V5 对照。评分输入省去坐标、包时钟、信标身份和逐包残差。这个入口可从公开树运行，复算范围从归档派生误差开始。原始预测到定位误差的独立复核在发布前从内部冻结归档完成。[公开评分清单](public-receipt.json) · [模型提案](research/call-01/verified_output.json) · [Verifier 裁决](research-verdict.json)

研究报告中的原始回执链接和 `probability_study review` 指向本地完整归档。原始清单继续作为这些产物的哈希凭据。公开发布保留研究运行涉及的代码和小型校准产物。原始输入数据、完整预测归档、包含机器路径的调用回执以及历史大型归档留在原存放位置。公开复核不下载数据、不启动模型推理，也不需要留出集。[原始归档清单](manifest.json)
