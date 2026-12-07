活动素材替换记录（2026-12-01）

目标：GitHub/NPPS4，51376 实例；活动 102（友情大合战）和 39（首届 Medley Festival）。
两张 banner 同时用于首页轮播和底部“活动”列表的入口，两张大图用于对应活动主页。

资源映射：
- coop-banner.png -> assets/image/event/banner/e_cp_07.png（428 x 170）
- coop-background.png -> assets/image/event/origin28/top_01bg.png（原画 1380 x 640，沿用原生 1386 x 640 页面矩形）
- mf-banner.png -> assets/image/event/mf_first/banner.png、menu.png（428 x 170）
- mf-background.png -> assets/image/event/mf_first/background.png（原画 1380 x 640，沿用原生 1386 x 640 页面矩形）
- 新大图已含人物、标题：协力 top_01navi 和 MF navi、title 改为透明图层；协力原标题本来为空白，保持原样。
- banner 仅去除外围透明留白并等比适配入口，文字、人物及日期内容不重绘。
- 保留 assets/ 与 en/assets/ 两种资源路径；所有文件以最终文件名进行 JP Honky v4 加密。

下发：download/event 在登录资源检查时提供新的 type-5 资源 ZIP。
新 package_id=941383326，ZIP=static/event-art/events-1459189e7b66.zip，10,275,353 字节。
ZIP 为原生流式读取使用的 STORE 格式；完成标记放在最后。未安装/失败重试仍提供，已有标记则跳过。
只在已配置首届 MF 包且活动可见时提供；原有三个 MF 资源包保持不变。
服务器已加载的 Python 模块不会因文件复制立即更新。按用户此前约定不自动重启：
请手动重启 51376 服务，再彻底关闭并重新打开游戏，等待登录时下载完成。
手机若正在活动界面，旧纹理可能仍在内存，需要完整重开应用。

没有生成新 APK/IPA，也没有修改现有客户端；以保留的 0.5.16 安卓/iOS 为检查基准。
活动规则、曲库、奖励、账户数据库、进度、开闭时间、mfpack 内容均未修改。
素材内日期按用户图片原样保留：12/5 06:00—12/7 06:00。
当前服务器两个活动的 end_at 仍为 1796693715（2026-12-08 01:35:15 UTC）；本次不调整活动排期。

验证结果：
1. 登录/资源：通过最终候选的严格 JP 解密、所有 LINK->TEXB 闭包、纹理几何/点击图边界、像素回读、ZIP CRC。
   实际安卓与 iOS 0.5.16 下载 Lua 均执行：识别新完成标记并正确加入 excluded_package_ids。
   候选实际 download_event 函数（隔离鉴权/无账户数据库）与真实 ASGI StaticFiles HTTP 读取通过：
   首次提供、重试、已装跳过、Android/iOS、非活动包、隐藏活动、无首届包、其他下载保持不变。
2. 活动首页：实际两端 EventContents/TeamEventModel Lua 返回新包覆盖的背景/人物/标题路径；
   最终资源完整可解密，menu/banner 别名一致。素材预览已查看。
   图形引擎、实际手机显示和真实登录未验证，不能把 Lua/HTTP 边界检查当作真机通过。
3-8. 选曲/匹配/加成/演唱会/结算/奖励：未改相关代码和资源；本次未重复运行完整 gameplay 流程。
9. 安装包：本次不出包，APK/IPA/签名均保持原样。

原始 PNG 与 manifest 在 resources/events/art_20261201；检查详细证据见 checks.json。
本次构建脚本和严格解密编码器随同保存在 build-source.zip，供后续重新构建素材包。
线上切换前旧 download.py 已独立备份；如需回退，先恢复备份中的该文件并手动重启。
回退服务器下载列表不撤销手机已下载图片；恢复手机图片需发布新的回退资源包/新完成标记。
