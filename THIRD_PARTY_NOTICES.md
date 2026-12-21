# 第三方组件与素材声明

本仓库以 [MIT 许可证](LICENSE) 发布。以下是随仓库分发或运行时依赖的第三方组件，
其版权归各自作者所有，并按各自的许可证条款使用。

## 随仓库分发的字体

`renderer/fonts/` 下的四款 Noto 字体（Noto Sans SC / Noto Sans JP / Noto Serif SC / Noto Serif JP），
许可证均为 **SIL Open Font License 1.1**，版权归 Google LLC 所有，字体文件未做修改。
各字体的许可证全文随文件放在 `renderer/fonts/OFL_*.txt`。

- <https://scripts.sil.org/OFL>
- 用途：成片画面中的歌词、译文、歌名与档案信息。

## 运行时依赖（不随仓库分发）

| 组件 | 用途 | 许可证 |
|---|---|---|
| Python | 运行环境 | PSF License |
| NumPy | 数值计算 | BSD-3-Clause |
| Pillow | 图像绘制与字体渲染 | MIT-CMU |
| moderngl | OpenGL 逐帧合成 | MIT |
| OpenCV | 面部跟踪 | Apache-2.0 |
| requests | 联网获取歌词/歌单 | Apache-2.0 |
| opencc-python-reimplemented | 繁体转简体 | Apache-2.0 |
| ffmpeg | 解码、混流、编码 | LGPL / GPL（视构建而定） |
| Node.js | 拉取在线歌单表（可选） | MIT |

## 关于本项目的使用范围

本仓库只包含**工具链代码**，不包含任何录音、歌曲音频、视频成片或第三方美术资源。
README 中的两张图片是实际出片帧，仅用于展示效果。
通过接口获取的歌词与封面版权归原权利人所有，仅供个人学习与本地使用；
使用者需自行确保对所处理素材拥有相应权利，并遵守所在平台的服务条款。
