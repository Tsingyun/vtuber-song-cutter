# -*- coding: utf-8 -*-
"""歌切 MP4 渲染器（live 版式）：主播实时画面 + 动态歌词 → 4K60 MP4。

设计目标与边界
--------------
· 复用旧版 MP4 输出链路（song_cutter → 本脚本 → ffmpeg 混流），不新建管线。
· 与 renderer/gpu_render.py（A 唱片封面版）**并行存在**，旧版一行不动，可随时回退。
· 解码走 NVDEC、合成走 OpenGL、编码走 NVENC —— 三段都在显卡上，中间只有两次
  必要的内存搬运（源帧 nv12 下载 3.1MB/帧、4K 成片 RGB 回读 24.9MB/帧），
  这是「用 Python + ffmpeg 管道」这条链路无法消除的下限，已实测不是瓶颈。

歌词版式与动效继承 A 方案（renderer/player/index.html drawLyrics）：
  · 字体 —— 粗体无衬线（Noto Sans 700），不是细体字幕；译文同族 500，只降字号与字重。
  · 动效 —— scrollY dt*5.5；act 聚焦 dt*9 / 失焦 dt*4.2；bl 当前行 dt*12 / 其余 dt*5.5；
    透明度 已唱 .30 / 当前 1.0（未唱 .42，单遍卡拉 OK 填充）/ 未唱 .20+.30·exp(-(d-1)/1.7)；
    字号 1.0→1.16（以原文底边为锚向上生长）；视口上下沿淡出；长行按演唱进度横移。
  · 版面 —— 只有字、色、光：颜色由这一帧的环境色决定（深场 + 焦点柔光），
    没有任何框线 / 圆环 / 点阵 / 空心大字 / 频谱条（#164 明确移除）。
"""
from __future__ import annotations

import base64
import io
import json
import math
import os
import queue
import re
import subprocess
import sys
import threading
import tempfile
from contextlib import suppress
import time

import moderngl
import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# ---------------- 设计坐标（×res 得输出分辨率） ----------------
SW, SH = 1920.0, 1080.0
PANEL_W = SW * 0.55                 # 人物面板宽（55%，与新播放器一致）
PANEL_X = 0.0
LYR_X = 1102.0                      # 歌词列左缘（文字起点 / 淡入边界都按这条线算）
# 当前行标记（浅色短横条）：必须**完全**落在歌词安全区内。
# 安全区左界 = 人物面板右缘 PANEL_W(=1056)。旧值 LYR_X−158 = 944 越界 112px，
# 横条已经压在实况画面上（§167）。现在 1066~1092，距文字左缘 10px：
# 只改位置与长度，颜色/粗细/透明度一律不动。
LYR_MARK_X = LYR_X - 36.0
LYR_MARK_W = 26.0
LYR_MARK_H = 3.0
MARK_ALPHA = 0.46                   # 横条不透明度：它是「指针」不是高亮，压到 0.5 以下
# 超宽行向左滚动时横条渐隐（§168）：文字左缘从 LYR_X 一路左移，会压过 1066~1092 的横条。
# 滚动 ≤ 8px 时横条照旧（短句永不触发）；滚到 40px 时完全透明 —— 此时文字左缘已到
# LYR_X−40，整条横条都被字盖住，再留着就只是两道叠在一起的横线。
MARK_ROLL_FADE = (8.0, 40.0)
LYR_W = 722.0                       # 列宽：LYR_X + 722 = 1824 = 底栏时间码右对齐线
LYR_SAFE = LYR_W - 8.0             # 长行装框上限：留 8px 呼吸。**超过也不缩字号**，
                                   # 只标记为「需滚动」，由活动行左移读完（§200）
LYR_FADE_R = (LYR_X + LYR_W - 68.0, LYR_X + LYR_W)   # 右缘软淡出（只对「宽于列宽」的行启用）：
                                    # 超宽行滚到尾时右端会顶到列框，不淡就是硬切半个字（§166.5）
LYR_FADE = (LYR_X - 104.0, LYR_X)   # 左缘软淡出区间（设计坐标 / 屏幕空间），宽度 ≈ 2 倍字宽：
                                    # 滚出列框的文字在这里化到 0；竖条右缘在 LYR_X−113，
                                    # 落在窗口之外，横移永远压不到它，也不会出现「半个字」的断口
LYR_TOP = 118.0                     # 歌词视口上沿
LYR_BOT = 902.0                     # 歌词视口下沿（再往下是底栏）
FOCAL_Y = 296.0                     # 活动行 em 框顶边（画面上部 1/3）
BASE_WEIGHT = 700                   # 原文一律粗体（A 方案辨识度的来源，不许退成细体）
# ---- 排版参数：中日文各一套，不再共用 ----
# 共用同一套参数的后果（§167）：汉字是方块字、笔画满格，与假名混排的日文在同样
# 字号/行距下「视觉密度」完全不同 —— 中文看着挤、日文看着松。汉字视觉重量 ≈ 假名的
# 1.15 倍，所以中文取略小字号 + 略大行距系数，让两边的字面密度落到同一个观感上。
#   px     主字号（设计像素）
#   pitch  行推进（无译文时的相邻两行 em 框顶距）
#   tr_px  译文字号
TYPE = {
    "zh": dict(px=50.0, pitch=96.0, tr_px=23.0),
    "ja": dict(px=52.0, pitch=92.0, tr_px=24.0),
}
TR_EXTRA = 26.0                     # 有译文时行推进的额外量（译文块 + 与下行的呼吸）
TR_DY = 33.0                        # 译文基线相对原文基线的下移量（成对贴在原文脚下）
# 译文与**原文墨迹底**的最小光学间隙（设计 px）。TR_DY 是「按基线」量的，而基线下还有
# 降部：拉丁 g/y/p 与半角逗号下探 ~0.22em，中文「，」「（）」下探 ~0.13em。基线恒定
# 33px 意味着「有降部的行」译文会被墨迹压住 —— 2026-12-06《在银河中孤独摇摆》实测：
# Latin 行降部 11px，活动行放大 1.14 倍后间隙 −2.6px（负值，直接叠字）；中文逗号行
# 也只剩 4.0px。改法见 _build_sprites：逐行量墨迹底，只给「降部超过常规」的行补足到
# 这个间隙，无降部的行 tdy 仍是 33.7（+0.7px 设计值 ≈ 4K 下 1.4px，看不出来）。
TR_MIN_GAP = 7.0
TRANS_K = 0.60                      # 译文 / 原文 的不透明度比例（**常数**：两条曲线同步变化）
TRANS_WEIGHT = 500                  # 译文与原文同族同风格，只靠字号 + 字重分主次
PAD_EM = 22.0                       # 原文精灵内边距：要容得下最大模糊半径（6.4×2 超采样 ≈ 19）
PAD_TR = 12.0                       # 译文精灵内边距
SCALE_ACT = 0.14                    # 活动行放大比例（围绕 em 框中心对称缩放，不吃上下间距）
LYR_PREHEAT_FADE = 0.4             # 开唱前第一行的淡入时长（§184：前奏期常显，不再只预热 3s）
BLUR_MAX = 5.6                      # 未唱行最大模糊（旧值 12：糊成一团灰块，行距会被吃平）
INK_TINT = 0.22                     # 歌词墨色向画面色相偏移的强度（0 = 纯白，1 = 满色相）
COVER_SEC = 3.0                     # 片头封面的默认时长（秒，静音）
TITLE_PX = 74.0
LABEL_PX = 11.5
CLOCK_PX = 25.0
# ---- 左下角署名 + 档案块（2026-12-03 三改：改「基线口径」+ 间距走 7px 网格）----
# 旧版用 text_mask（按 ink bbox 裁画布）再把精灵左上角钉在同一个 y —— 各段画布高度
# 随内容浮动，「发行」墨迹底 18.5 而「2011」只有 16.0，同一行里数字基线上浮 2.5 设计px
# （4K = 5px），肉眼就是「年份没坐在同一条线上」。改用 em_mask（固定 em 框、基线钉死
# 在 pad+asc）后，所有段 base 恒为 21.5，一列字只有一条基线。
#
# 行位改成**基线**坐标：底栏下沿紧挨进度条(y=1032)。vocal 墨迹底 = base+0.5 = 1011.5，
# 距条 20.5px；行距 21（与原版视觉位置逐像素一致，只是不再漂）。
FOOT_X = 98.0            # 底栏左缘（歌名与三行小字共用同一条缩进线）
FOOT_ARTIST_BASE = 990.0
FOOT_VOCAL_BASE = 1011.0
# 间距统一为 7px 网格：标签↔值 7（1 格）、字段↔字段 21（3 格）、分组↔分组 35（5 格）。
# 三级都能被 7 整除 → 整行读起来是「同一把尺子」量出来的，不是随手留白。
FOOT_META_GAP = 35.0     # vocal 墨迹右缘 → 第一个档案字段（分组：署名 | 资料）
FOOT_META_GAP_IN = 21.0  # 档案字段之间（专辑 ↔ 发行）
FOOT_META_GAP_LV = 7.0   # 标签 ↔ 值
# 结尾渐隐：歌末前 FADE_SEC 起淡到全黑，随后保持 TAIL_SEC 纯黑（与 song_cutter 同步）
FADE_SEC = 2.6
TAIL_SEC = 0.7
# 环境色时间平滑系数（EMA，每帧）。0.06 → 时间常数约 17 帧 ≈ 0.28s：
# 逐帧抖动被压平，换场景仍跟得上。调大＝更"粘"，调小＝退回逐帧闪（§179）
AMB_SMOOTH_K = 0.06

INK = (242 / 255.0, 236 / 255.0, 230 / 255.0)
ACCENT = (232 / 255.0, 164 / 255.0, 182 / 255.0)
BG = (6 / 255.0, 6 / 255.0, 8 / 255.0)
# 封面 → 正片的交接亮度。两端都停在这一档，转场才不会撞出纯黑帧：
# 封面末尾淡到 COVER_OUT_ALPHA，正片第一帧叠黑 (1−COVER_OUT_ALPHA)，两边亮度相等（§172）。
COVER_OUT_ALPHA = 0.30
COVER_OUT_SEC = 0.45       # 封面收尾淡出时长
COVER_IN_SEC = 0.25        # 正片起手淡入时长

FSRC = {
    "serif_jp": ["renderer/fonts/NotoSerifJP_wght_.ttf",
                 "C:/Windows/Fonts/NotoSerifJP-VF.ttf"],
    "serif_sc": ["renderer/fonts/NotoSerifSC_wght_.ttf",
                 "C:/Windows/Fonts/NotoSerifSC-VF.ttf"],
    "sans_sc": ["renderer/fonts/NotoSansSC_wght_.ttf",
                "C:/Windows/Fonts/NotoSansSC-VF.ttf"],
    # 日文歌用同族的 JP 版（假名 / 汉字字形是日文写法，与 SC 同设计，视觉上是一套字）
    "sans_jp": ["renderer/fonts/NotoSansJP_wght_.ttf",
                "C:/Windows/Fonts/NotoSansJP-VF.ttf"],
}

VS = """
#version 330
in vec2 in_pos;
in vec2 in_uv;
uniform vec2 u_res;
out vec2 v_uv;
out float v_sx;          // 设计坐标 x（像素）：给 FS_TXT 做「屏幕空间」的左缘软淡入
void main(){
    v_uv = in_uv;
    v_sx = in_pos.x;
    float x = in_pos.x / u_res.x * 2.0 - 1.0;
    float y = 1.0 - in_pos.y / u_res.y * 2.0;
    gl_Position = vec4(x, y, 0.0, 1.0);
}
"""

NV12 = """
vec3 nv12(sampler2D ty, sampler2D tuv, vec2 uv){
    float y = texture(ty, uv).r * 255.0;
    vec2 c = texture(tuv, uv).rg * 255.0;
    float Y = (y - 16.0) / 219.0;
    float U = (c.r - 128.0) / 224.0;
    float V = (c.g - 128.0) / 224.0;
    return clamp(vec3(Y + 1.5748 * V, Y - 0.1873 * U - 0.4681 * V, Y + 1.8556 * U), 0.0, 1.0);
}
"""

FS_SMALL = """
#version 330
in vec2 v_uv;
out vec4 f_color;
uniform sampler2D u_y, u_uv;
""" + NV12 + """
void main(){
    f_color = vec4(nv12(u_y, u_uv, v_uv), 1.0);
}
"""

FS_AMB = """
#version 330
in vec2 v_uv;
out vec4 f_color;
uniform sampler2D u_bg;
uniform sampler2D u_prev;
uniform float u_k;
void main(){
    /* 环境色：96x54 的源帧上取 6 个固定点做平均，得到这一帧的整体色调。
       只取「色」不取「形」——人形亮斑不会被放大成鬼影（那是旧版的硬伤）。 */
    vec3 a = texture(u_bg, vec2(0.14, 0.18)).rgb;
    vec3 b = texture(u_bg, vec2(0.50, 0.22)).rgb;
    vec3 c1 = texture(u_bg, vec2(0.86, 0.18)).rgb;
    vec3 d = texture(u_bg, vec2(0.14, 0.82)).rgb;
    vec3 e = texture(u_bg, vec2(0.50, 0.78)).rgb;
    vec3 f = texture(u_bg, vec2(0.86, 0.82)).rgb;
    vec3 raw = (a + b + c1 + d + e + f) / 6.0;
    /* 这里必须**冻结**，不能做逐帧平滑（§181）。
       原因有两个，都是实测出来的：
       ① 这块缓冲只有 8 位。一步只走 6% 时增量常常不到 1 个码值，写回去四舍五入
          又回到原值 —— 值会永远停在原地；一旦停在 .5 附近，它就在相邻两档之间
          每帧来回跳，整片背景跟着闪，这就是观众说的"不断闪烁"。
       ② 只要背景每帧变哪怕一点点，编码器就得每帧重画整块面积，码率被吃掉后
          直接把渐变压成一条条硬边：同一张画面静止时最宽色带 106 行，按原来的
          速度漂移时 586 行（×5.5）。
       所以差值小于 30 个码值就**完全不动**；真的换场景了才用原来的步长慢慢收敛过去。
       阈值定 30（不是 4）是实测定标：源画面平均色本身每秒都在抖（每通道标准差 7.3、
       峰峰 48 码值），阈值 4 时整首歌背景要变 1459 次 —— 那等于没冻结；阈值 30 时
       整首歌只变 2 次，只在真正换场景时跟一次。 */
    vec3 prev = texture(u_prev, vec2(0.5)).rgb;
    vec3 dlt = abs(raw - prev);
    float mch = max(dlt.r, max(dlt.g, dlt.b));
    vec3 outc = prev;
    if (mch > 30.0 / 255.0) {
        outc = mix(prev, raw, clamp(u_k, 0.0, 1.0));
    }
    f_color = vec4(outc, 1.0);
}
"""

FS_BG = """
#version 330
in vec2 v_uv;
out vec4 f_color;
uniform sampler2D u_amb;
uniform vec2 u_res;
float hash21(vec2 p){
    p = fract(p * vec2(123.34, 456.21));
    p += dot(p, p + 45.32);
    return fract(p.x * p.y);
}
float vnoise(vec2 p){
    vec2 i = floor(p), fr = fract(p);
    fr = fr * fr * (3.0 - 2.0 * fr);
    return mix(mix(hash21(i), hash21(i + vec2(1.0, 0.0)), fr.x),
               mix(hash21(i + vec2(0.0, 1.0)), hash21(i + vec2(1.0, 1.0)), fr.x), fr.y);
}
/* 4x4 Bayer 有序抖动矩阵：值域 [-0.5, +0.5)，单位是「输出码值」。
   用有序抖动而不是白噪声，是因为它把 1 个量化台阶的跳变摊成 16 级空间图案，
   缩放到 1080p 观看时被平均掉，色带就消失了；白噪声要同样效果得加大幅度，
   编码器又会当细节抹平。矩阵图案固定 → 不会逐帧闪。 */
float bayer4(vec2 px){
    int x = int(mod(px.x, 4.0));
    int y = int(mod(px.y, 4.0));
    const float m[16] = float[16](
         0.0,  8.0,  2.0, 10.0,
        12.0,  4.0, 14.0,  6.0,
         3.0, 11.0,  1.0,  9.0,
        15.0,  7.0, 13.0,  5.0);
    return (m[y * 4 + x] + 0.5) / 16.0 - 0.5;
}
void main(){
    vec2 p = v_uv;
    /* 环境色由 FS_AMB 单独算好（6 点平均 + 时间平滑），这里只取最终结果。
       逐帧平均的原始值会让整块背景的亮度/色相每帧跳一档 —— 满屏大面积铺开就是「在闪」。 */
    vec3 amb = texture(u_amb, vec2(0.5)).rgb;
    float lum = dot(amb, vec3(0.299, 0.587, 0.114));
    amb = clamp(mix(vec3(lum), amb, 1.45), vec3(0.0), vec3(1.0));   // 提饱和：色要站得住

    /* ---- 左半（人物面板底）：几乎全被视频盖住，只在溶解边与底部渐隐处露一点 */
    vec3 left = mix(vec3(0.023, 0.021, 0.026), amb * 0.10, 0.40);
    vec2 dd = (p - vec2(0.21, 0.90)) * vec2(1.45, 4.6);
    left *= (1.0 - 0.86 * exp(-dot(dd, dd) * 1.55));

    /* ---- 右栏：一块「有颜色的深场」，不是纯黑。
       色相全部来自这一帧的环境色 → 换场景自动换色，不需要人工配色。
       亮度归一到 0.132：白字压上去的对比度 ≈ 12:1，任何色相下都清楚。 */
    vec3 field = amb;
    float fl = max(0.02, dot(field, vec3(0.299, 0.587, 0.114)));
    field = field * (0.112 / fl);
    // 上亮下暗。**不能用 smoothstep**：它两端导数为 0，顶部/底部各有上百行亮度不动，
    // 8bit 量化后就是一条同色横带（实测最长 176 行 = 52 屏幕像素高，满屏可见）。
    // 线性曲线导数处处非零，台阶均匀摊到全屏（§179）。
    // 再给一个 5% 的斜向分量：等亮度线从水平变成 2.9° 斜线 —— 水平条带在方形画面上
    // 最容易被读成「色带」，一斜就散掉了（人眼对斜向渐变的容差高得多）。
    float gy = clamp(p.y + 0.05 * (p.x - 0.5), 0.0, 1.0);
    field *= mix(1.32, 0.54, gy);

    // 接缝溢光：人物那侧的光往歌词区洇过来 → 两块区域不是「板上钉板」拼的
    float sx = (p.x - 0.565) / 0.20;
    field += amb * 0.10 * exp(-sx * sx);

    // 焦点柔光：活动行所在高度一团极宽的椭圆光，把当前行「托」起来
    vec2 g = (p - vec2(0.775, 0.325)) * vec2(1.0 / 0.34, 1.0 / 0.30);
    field += amb * 0.080 * exp(-dot(g, g) * 2.1);

    // 右缘收暗：画面要有边界，但不用画线。**同样避开 smoothstep** —— 它在那 14% 宽度里
    // 也会压出上百行同色（和垂直渐变同一个病），改线性即可。
    field *= mix(1.0, 0.74, clamp((p.x - 0.86) / 0.14, 0.0, 1.0));

    // 歌词列的磨砂底：从接缝左侧就开始往 field 过渡，到 0.58(=1114) 已经完全落在
    // 深色磨砂区里 —— 高亮行（含前缀横条 1066 起）不会压到人物头发/肩膀的高光上（§167）。
    vec3 col = mix(left, field, smoothstep(0.26, 0.58, p.x));

    /* 色度压到接近中性（§179 三改）：这块背景本来就只有 1~2 码值的色度差（几乎无彩），
       但 2 码值在 8bit + 4:2:0 下就是两三条 300 行宽的色带 —— 断层的落点就在这儿。
       压到 1 码值以内，色度就没有「断层」可言；保留 40% 让画面仍是冷调而不是死灰。 */
    float cl = dot(col, vec3(0.299, 0.587, 0.114));
    col = mix(vec3(cl), col, 0.40);

    /* ---- 抖动：亮度一层 + 色度一层（§179 三改，§181 定量重定标）
       实测旧成片右栏纯背景：亮度 17 级（最长平台 196 行），但 Cb 只有 2 级、Cr 只有 3 级，
       最长平台 668 / 360 行 —— **观众看到的「色彩断层」主体是色度，不是亮度**。
       暗场背景本身几乎无彩（Cb 127~128、Cr 130~132），跨度就 1~2 码值，8bit 量化后
       必然只剩两三条 300 行宽的色带；而旧版加的是三通道**同量**灰度抖动，对色度
       恰好完全抵消（dCb = -0.169dR - 0.331dG + 0.5dB，三通道同量时和为 0），白做。

       §181 关键修正：抖动的**幅度**才是生死线。上面两轮用的 ±0.5 码值（1 码值峰峰）
       低于编码器在这一带的量化步长，实测"加了抖动"和"完全不抖"解码出来逐像素相同 ——
       所以前两轮怎么调都看不出变化。定标后：
         ① 亮度：Bayer 4x4，频率 1 输出像素，2.2 码值峰峰值（±1.1 码值）。
            实测同一段背景：1.5 码值峰峰 → 最长色带 150 行；2.2 → 37 行。
            4K 下 ±1.1 码值 ≈ ±2% 亮度，1 像素尺度，看不出颗粒，只把硬边摊成细纹。
         ② 色度：R / B 各自独立抖，格子对齐 4:2:0 的 2x2 色度样本。
            B ±1.5 码值 → Cb ±0.75；R ±2.5 码值 → Cr ±1.25。
            实测 U 平面最长色带 406 行→35 行、V 平面 81→13，长色带条数归零。 */
    vec2 px = v_uv * u_res * 2.0;            // 输出像素网格（1 格 = 1 输出 px）
    float bd = bayer4(px) * (2.2 / 255.0);
    vec2 cp = floor(v_uv * u_res);           // 2x2 输出 px = 一个色度样本
    float cb = hash21(cp) - 0.5;
    float cr = hash21(cp + vec2(91.7, 43.3)) - 0.5;
    col.b += cb * (6.0 / 255.0);             // ±1.5 码值进 B → Cb ±0.75
    col.r += cr * (10.0 / 255.0);            // ±2.5 码值进 R → Cr ±1.25
    /* 低频纹理：**绝对不许随时间移动**。
       它原来跟着 u_frame 每帧挪 0.004 格 —— 幅度虽小，却让整片背景每帧都有像素
       变化，编码器只能每帧重画一遍这块面积，码率被吃掉后就把渐变压成一条条硬边；
       同时边界随纹理移动 = 观众看到的"闪烁"。实测（§181）同一张画面：
       完全静止时最宽色带 106 行，按原来的速度漂移时 586 行（×5.5）。
       静止后它只是首帧的一次性成本，之后编码器直接跳过。 */
    float ln = vnoise(v_uv * vec2(160.0, 90.0)) - 0.5;
    col += bd + ln * (1.2 / 255.0);
    f_color = vec4(clamp(col, 0.0, 1.0), 1.0);
}
"""

FS_VID = """
#version 330
in vec2 v_uv;
out vec4 f_color;
uniform sampler2D u_y, u_uv;
uniform vec4 u_crop;
uniform vec4 u_fade;
""" + NV12 + """
void main(){
    vec2 p = v_uv;
    vec2 uv = u_crop.xy + p * u_crop.zw;
    vec3 c = nv12(u_y, u_uv, uv);
    // 右缘溶解 → 交给背景，不是硬边
    float a = 1.0 - smoothstep(u_fade.x, u_fade.y, p.x);
    // 底部渐隐到背景色（给底部标题让位）
    float b = smoothstep(u_fade.z, u_fade.w, p.y);
    a *= (1.0 - b * 0.92);
    f_color = vec4(c, a);
}
"""

FS_TXT = """
#version 330
in vec2 v_uv;
in float v_sx;
out vec4 f_color;
uniform sampler2D u_tex;
uniform sampler2D u_amb;   // 96x54 环境帧：墨色的色相从这里取
uniform vec4 u_color;
uniform vec4 u_fill;   // x: 填充像素（纹理空间，<0 关闭）; y: 过渡宽; z: 未唱系数
uniform vec2 u_fade_l; // 左缘软淡入区间（设计坐标，u_fade_l.y <= u_fade_l.x 即关闭）
uniform vec2 u_fade_r; // 右缘软淡出区间（同上，只在超宽行滚动时开）
uniform vec2 u_size;   // 纹理绘制尺寸（像素）
uniform float u_tint;  // 墨色向环境色相偏移的强度（0 = 纯白）
void main(){
    vec2 p = v_uv;
    float a = texture(u_tex, p).a;
    // 长行横向滚动时，滚出列框的字在 [x0, x1] 内化掉。作用在**屏幕横坐标**上，
    // 所以同一行滚到哪儿、放大多少倍，淡出边界都钉在列框上。
    if (u_fade_l.y > u_fade_l.x) {
        a *= smoothstep(u_fade_l.x, u_fade_l.y, v_sx);
    }
    // 右缘同理：超宽行滚到尾时最后一字顶在列框上，软化掉才不像「被裁掉」
    if (u_fade_r.y > u_fade_r.x) {
        a *= 1.0 - smoothstep(u_fade_r.x, u_fade_r.y, v_sx);
    }
    if (u_fill.x >= 0.0) {
        float x = p.x * u_size.x;
        float m = smoothstep(u_fill.x - u_fill.y, u_fill.x + u_fill.y, x);
        // m=0 已唱（满亮）→ m=1 未唱（乘系数）。单遍完成，不再两遍叠加提亮。
        a *= mix(1.0, u_fill.z, m);
    }
    /* 墨色 = 近白 × 这一帧的色相。做法：把环境色按最大通道归一成「纯色相」，
       再只允许各通道向下偏移 → 亮度只降不升，色相跟着画面走，且永远不会变灰变脏。 */
    vec3 amb = texture(u_amb, vec2(0.52, 0.34)).rgb;
    float am = max(0.02, max(amb.r, max(amb.g, amb.b)));
    amb = amb / am;
    vec3 rgb = clamp(u_color.rgb * (vec3(1.0) + (amb - vec3(1.0)) * u_tint), 0.55, 1.0);
    f_color = vec4(rgb, a * u_color.a);
}
"""

FS_SOLID = """
#version 330
in vec2 v_uv;
out vec4 f_color;
uniform vec4 u_color;
void main(){ f_color = u_color; }
"""

# 封面层：整张 RGBA 位图（PIL 里合成），只乘一个全局 alpha 做淡入淡出。
# 与 FS_TXT 的区别：文字层只读掩膜的 a 分量、颜色由 uniform 给；封面要保留 rgb。
FS_IMG = """
#version 330
in vec2 v_uv;
out vec4 f_color;
uniform sampler2D u_tex;
uniform float u_alpha;
void main(){
    vec4 c = texture(u_tex, v_uv);
    f_color = vec4(c.rgb, c.a * u_alpha);
}
"""

def log(*a):
    print(*a, flush=True)


# ---------------- 文字 ----------------
_font_cache: dict = {}


def font_path(kind: str) -> str | None:
    for c in FSRC.get(kind, []):
        p = c if os.path.isabs(c) else os.path.join(ROOT, c)
        if os.path.exists(p):
            return p
    return None


def get_font(kind: str, px: float, weight: int = 400):
    key = (kind, round(px, 1), weight)
    if key in _font_cache:
        return _font_cache[key]
    path = font_path(kind)
    f = None
    if path:
        try:
            f = ImageFont.truetype(path, int(round(px)))
            try:
                f.set_variation_by_axes([weight])
            except Exception:
                pass
        except Exception:
            f = None
    if f is None:
        f = ImageFont.load_default()
    _font_cache[key] = f
    return f


def text_mask(text: str, kind: str, px: float, weight: int = 400,
              pad: float = 10.0, ss: float = 2.0, blur: float = 0.0):
    """生成 alpha 掩膜。返回 (PIL L 图, 设计宽, 设计高, 逐字 x[设计像素])。"""
    fpx = max(4, int(round(px * ss)))
    ppad = pad * ss
    font = get_font(kind, fpx, weight)
    dummy = ImageDraw.Draw(Image.new("L", (4, 4)))
    try:
        bbox = dummy.textbbox((0, 0), text, font=font)
    except Exception:
        bbox = (0, 0, int(fpx * len(text) * 0.6), fpx)
    w = max(1.0, bbox[2] - bbox[0] + ppad * 2)
    h = max(1.0, bbox[3] - bbox[1] + ppad * 2)
    img = Image.new("L", (max(1, int(round(w))), max(1, int(round(h)))), 0)
    d = ImageDraw.Draw(img)
    ox, oy = ppad - bbox[0], ppad - bbox[1]
    d.text((ox, oy), text, font=font, fill=255)
    if blur > 0.01:
        img = img.filter(ImageFilter.GaussianBlur(blur * ss))
    xs = []
    for i in range(len(text)):
        try:
            pre = float(font.getlength(text[:i]))
        except Exception:
            pre = i * fpx * 0.6
        xs.append((ox + pre) / ss)
    return img, img.size[0] / ss, img.size[1] / ss, xs


def em_mask(text: str, kind: str, px: float, weight: int = 400,
            pad: float = 22.0, ss: float = 2.0):
    """**统一 em 框**的文字掩膜：画布高度恒定、基线钉在固定位置。

    旧版（text_mask）按 ink bbox 裁画布 —— 行高随「这行有没有降部 / 标点 / 拉丁字母」
    在 80~89px 之间浮动，而版面用的是固定行推进，于是**每一行的基线都在漂**：
    有的行看着离上一行近、离下一行远，整列读起来一条一条不齐（§167 实测 h=81.5~88）。

    改成固定 em 框后：
      · 所有行画布尺寸相同（= 升部 + 降部 + 2×pad）→ 行距只由 pitch 决定；
      · 基线永远落在 pad+asc 处 → 缩放/淡入/模糊都不改变基线位置。
    返回 (L图, 宽, 高, 逐字 x, 基线 y, asc, em 框高)，单位全是设计像素。
    """
    fpx = max(4, int(round(px * ss)))
    ppad = pad * ss
    font = get_font(kind, fpx, weight)
    asc, desc = font.getmetrics()
    tw = float(font.getlength(text or " "))
    w = max(1.0, tw + ppad * 2.0)
    h = max(1.0, float(asc + desc) + ppad * 2.0)
    img = Image.new("L", (max(1, int(round(w))), max(1, int(round(h)))), 0)
    d = ImageDraw.Draw(img)
    # anchor="ls" = 左基线锚点：给一个固定的基线坐标，字形自己往上往下长
    d.text((ppad, ppad + asc), text, font=font, fill=255, anchor="ls")
    xs = [(ppad + float(font.getlength(text[:i]))) / ss for i in range(len(text))]
    return (img, img.size[0] / ss, img.size[1] / ss, xs,
            (ppad + asc) / ss, asc / ss, (asc + desc) / ss)


# ---------------- LRC ----------------
LRC_RE = re.compile(r"\[(\d+):(\d+(?:[.:]\d+)?)\]")
WORD_RE = re.compile(r"<(\d+):(\d+(?:[.:]\d+)?)>")


def parse_lrc(text: str) -> list[dict]:
    """解析 LRC，行内 <mm:ss.xx> 逐字标签转成 (秒) 列表。与 gpu_render 同口径。"""
    out = []
    for raw in text.splitlines():
        m = LRC_RE.search(raw)
        if not m:
            continue
        t = int(m.group(1)) * 60 + float(m.group(2).replace(":", "."))
        body = LRC_RE.sub("", raw).strip()
        words = []
        plain = []
        pos = 0
        for wm in WORD_RE.finditer(body):
            if wm.start() > pos:
                seg = body[pos:wm.start()]
                plain.append(seg)
                for _ in seg:
                    # 首个逐字标签之前的字按「行首时刻」算，不能留 None（min/max 会炸）
                    words.append(words[-1] if words else t)
            wt = int(wm.group(1)) * 60 + float(wm.group(2).replace(":", "."))
            words.append(wt)
            pos = wm.end()
        if pos < len(body):
            seg = body[pos:]
            plain.append(seg)
            for _ in seg:
                words.append(words[-1] if words else t)
        txt = "".join(plain).strip()
        if not txt:
            continue
        # 去掉逐字标签后可能残留的空白差异
        if words and len(words) != len(txt):
            words = []
        out.append({"t": t, "text": txt, "words": words})
    out.sort(key=lambda x: x["t"])
    return out


def body_lang(text: str) -> str:
    kana = sum(1 for c in text if "\u3040" <= c <= "\u30ff")
    han = sum(1 for c in text if "\u4e00" <= c <= "\u9fff")
    latin = sum(1 for c in text if c.isascii() and c.isalpha())
    if kana >= 3:
        return "ja"
    if han >= 3:
        return "zh"
    if latin:
        return "en"
    return "ja"


def title_lang(text: str) -> str:
    """**标题**专用的语言判定：宁可偏 SC，绝不落到 JP 字库。

    `body_lang` 的 `han >= 3` 门槛是给整段歌词算的，挪到标题上会翻车：
    2 个字的纯汉字标题（「讨厌」「私奔」「眼泪」）han=2 → 落到 `return "ja"`，
    取 serif_jp / sans_jp。日文字库**没有简体专用字形**，`讨`/`厌` 直接排成
    两个 .notdef 叉框（2026-12-08《讨厌》片头实测，§203）。
    「私奔」能过纯粹因为 私/奔 都是日本常用字 —— 运气，不是设计。

    判据改成：有假名 → ja；没有假名但有汉字（哪怕只有 1 个）→ zh；
    有拉丁 → en；其余 → ja。思源 SC 同时覆盖简体与日文汉字，
    所以「kanji-only 的日文标题」走 SC 也不会缺字，反之则一定会缺。
    """
    kana = sum(1 for c in text if "\u3040" <= c <= "\u30ff")
    han = sum(1 for c in text if "\u4e00" <= c <= "\u9fff")
    latin = sum(1 for c in text if c.isascii() and c.isalpha())
    if kana:
        return "ja"
    if han:
        return "zh"
    if latin:
        return "en"
    return "ja"


# 行首不许出现的标点：断行时若恰好落在这些字符前，宁可让它跟着上一行（溢出几个 px，
# 远比「下一行开头一个逗号」好看）。
PUNCT_HEAD = "，。、！？；：）】」』》…》,.!?;:)]}"


def split_title_lines(title, fit_px):
    """封面主标题断行，返回 1~2 行文本。

    · 有空格：只在空格处断，断点取离 40% 字数最近的那个空格（整词不拆）；
    · 无空格的拉丁标题（Snowman / Believer ...）：**整词保持一行**，绝不从单词
      中间硬切（2026-12-25《Snowman》被切成「Sno / wman」）。放不下由 fit_px 缩字号；
    · 中日文：可在任意字间断（按 40% 处）；<=5 字且单行字号仍 >=200px 时保持一行
      （否则「366日」会被切成「36 / 6日」）。
    """
    title = (title or "").strip()
    n = len(title)
    if n == 0:
        return [""]
    if " " in title:
        spaces = [i for i, c in enumerate(title) if c == " " and 0 < i < n - 1]
        if spaces:
            cut = min(spaces, key=lambda k: abs(k - n * 0.40))
            l1, l2 = title[:cut].strip(), title[cut:].strip()
            return [l1] + ([l2] if l2 else [])
    has_cjk = any(ord(c) >= 0x2E80 for c in title)
    if not has_cjk:
        return [title]
    if n <= 5 and fit_px(title) >= 200.0:
        return [title]
    if n < 4:
        return [title]
    cut = max(1, int(round(n * 0.40)))
    return [title[:cut].strip(), title[cut:].strip()]


def _split_balanced(toks, sep, cap, wpx):
    """把 tokens 拆成**最少**行数，并在行数不变的前提下让各行宽度尽量均匀。

    纯贪心会得到「第一行塞满 620px、第二行只剩 90px」这种长短悬殊的版式，
    一屏里看着就是一宽一窄、重心乱跳（实测 Poker Face 第 123 秒）。
    行数先按贪心定死（不增加行数、不动节奏），再用一次线性划分 DP 把最宽行压到最小。
    """
    m = len(toks)
    if m == 0:
        return None

    def wt(i, j):
        return wpx(sep.join(toks[i:j]))

    # 1) 贪心求最少行数；单个词就超宽则放弃（交给硬拆）
    n, i = 1, 0
    while True:
        j = i
        while j + 1 <= m and wt(i, j + 1) <= cap:
            j += 1
        if j == i:
            return None
        if j >= m:
            break
        i = j
        n += 1

    # 2) 恰好 n 行的划分：最小化「最宽行」
    INF = float("inf")
    prev = [INF] * (m + 1)
    prev[0] = 0.0
    hist = []
    for _k in range(n):
        cur = [INF] * (m + 1)
        back = [-1] * (m + 1)
        for j in range(1, m + 1):
            for i in range(j - 1, -1, -1):
                w = wt(i, j)
                if w > cap:
                    if j - i == 1:
                        continue
                    break
                v = max(prev[i], w)
                if v < cur[j]:
                    cur[j] = v
                    back[j] = i
        hist.append(back)
        prev = cur
    if prev[m] == INF:
        return None

    cuts, j = [], m
    for k in range(n - 1, -1, -1):
        i = hist[k][j]
        if i < 0:
            return None
        cuts.append(sep.join(toks[i:j]))
        j = i
    cuts.reverse()
    return cuts


def _hard_split(txt, cap, wpx):
    """按字符硬拆，保证每行 <= cap。标点不留在行首。"""
    rows, cur = [], ""
    for ch in txt:
        if cur and wpx(cur + ch) > cap:
            if ch in PUNCT_HEAD:
                rows.append(cur + ch)
                cur = ""
                continue
            rows.append(cur)
            cur = ch
        else:
            cur += ch
    if cur.strip():
        rows.append(cur)
    return [r.strip() for r in rows if r.strip()]


class LiveRenderer:
    """一次构造，逐帧渲染，最后交给 NVENC。"""

    def __init__(self, job: dict, out_path: str):
        self.job = job
        self.out = out_path
        self.res = int(job.get("res") or 2)
        self.W = int(SW * self.res)
        self.H = int(SH * self.res)
        self.fps = int(job.get("fps") or 60)
        self.bitrate = int(job.get("bitrate") or 18_000_000)
        self.dt = 1.0 / self.fps
        self.head_pad = float(job.get("head_pad") or 0.0)
        # 片头封面：独立画面，**不参与**歌曲时间轴。帧序号前 cover_frames 帧画封面，
        # 之后所有时间换算都用 (i - cover_frames)/fps —— 这样歌词轴、head_pad、
        # 面部轨迹三处既有口径一行都不用改。
        self.cover_sec = float(job.get("cover_sec") or 0.0)
        self.cover_frames = int(round(self.cover_sec * self.fps))
        # 封面**严格**只画 cover_sec 秒（默认 3.0s）。第 cover_frames 帧就是正片第一帧，
        # 与音轨出声点重合（混流 adelay=cover_sec，head_pad=0 时出声点正是 cover_sec）。
        #
        # 曾经这里写成 cover_frames + head_pad*fps「把封面盖到出声点」——那是拿画面去
        # 补 head_pad 的坑：封面被拉长 1 秒，观众看到的是「该切了还没切」（§172）。
        # 正确做法是把 head_pad 本身消灭（SONGCUT_HEAD_PAD=0），而不是延长封面。
        self.cover_hold_frames = self.cover_frames
        self.cover_hold_sec = self.cover_hold_frames / float(self.fps)
        self.duration = float(job.get("duration") or 0.0) + self.head_pad
        # 结尾渐隐与纯黑保持：口径由 song_cutter 给（FADE_SEC / TAIL_SEC），
        # 渲染器只负责执行 —— 两处写死数值总有一天会对不上。
        self.fade_sec = float(job.get("fade_sec") or FADE_SEC)
        self.tail_sec = float(job.get("tail_sec") or 0.0)
        self.cut_start = float(job.get("cutStart") or 0.0)
        self.src = job.get("source") or ""
        self.preset = str(job.get("nvencPreset") or job.get("preset") or "p5")
        if not re.match(r"^p[1-7]$", self.preset):
            # song_cutter 的 job.preset 是 libx264 的 fast/medium，nv 侧不认，退回默认档
            self.preset = "p5"
        self.track = None
        self.lines: list[dict] = []
        self.scrollY = 0.0
        self.frame_no = 0
        self._prev_idx = -99
        self._crop_x = None
        self._crop_y = None
        self._clock: dict = {}          # 时间码纹理缓存（每帧都在变，不能每次新建纹理）

    def _set_type(self, lang: str):
        """取这一首的排版参数。中文 / 日文各一套（§167），不再拿日文参数套中文。"""
        self.lang = "zh" if lang == "zh" else "ja"
        t = TYPE[self.lang]
        self.px = t["px"]
        self.pitch = t["pitch"]
        self.tr_px = t["tr_px"]

    def _wrap_long_lines(self):
        """超宽行**折成多行**（§189），字号/行距/对齐全片统一。

        折行是「不缩字号」的第一手段：把装不下的长句拆成两行（必要时三行），
        每行都回到预设字号，整列重新整齐。折不动（中日文、或单个词就超宽）的，
        交给 `_draw_lyrics` 的横向滚动（§200）—— 两条路都不改字号。

        内容与顺序完全不变：只在原文的空格/字间插入断点，不增删字符。

        时间分配：有逐字标签就用该子行首字的时刻；没有就按**实测行宽**比例切分原行的
        [t, 下一行 t)。按宽度比按字数更准 —— `(she's got me like nobody)` 与
        `Oh oh oh` 字数相近、演唱时长差几倍。

        只对**拉丁歌词**折行：拉丁歌词是整段短语、超宽可达 2.6 倍，不折就读不完。
        中日文**不折**（折了把一句拆散，而且日文句子边界靠助词、断在三行外很难看），
        超宽时由横向滚动读完 —— 中文 15 字行只需滚 100~180px，比拆成两行更自然（§200）。
        """
        try:
            f = get_font(self.body_font, self.px * self.res, BASE_WEIGHT)
        except Exception:
            return

        def wpx(s):
            return sum(f.getlength(c) for c in s) / float(self.res)

        cap = (LYR_SAFE - 2.0) / (1.0 + SCALE_ACT)
        orig_n = len(self.lines)
        out, n_wrap = [], 0
        for idx, ln in enumerate(self.lines):
            txt = ln["text"]
            if "tkey" not in ln:
                ln["tkey"] = round(ln["t"] * 100)
            if wpx(txt) <= cap or body_lang(txt) != "en":
                out.append(ln)
                continue
            parts = self._split_row(txt, cap, wpx)
            if len(parts) <= 1:
                out.append(ln)        # 单个词就超宽（极罕见）→ 交给横向滚动（§200）
                continue
            n_wrap += 1
            nxt = self.lines[idx + 1]["t"] if idx + 1 < len(self.lines) else self.duration
            span = max(0.4, nxt - ln["t"])
            wsum = sum(wpx(p) for p in parts) or 1.0
            words = ln.get("words") or []
            # parse_lrc 在**没有逐字标签**时也会把每个字填成同一个行首时刻，于是
            # words 非空却毫无信息量：拆开的子行全部拿到同一个 t，译文的 key 也就
            # 全部命中同一行 —— 同一句译文在折开的每一行重复显示（2026-12-06 实测）。
            # 只有逐字时刻真的递增（末字比首字晚 0.05s 以上）才按字取时刻。
            _words_ok = (bool(words) and len(words) == len(txt)
                         and (words[-1] - words[0]) > 0.05)
            off, acc = 0, 0.0
            for j, p in enumerate(parts):
                if _words_ok:
                    st = words[min(off, len(words) - 1)]
                else:
                    st = ln["t"] + span * (acc / wsum)
                out.append({"t": round(st, 3), "text": p, "words": [],
                            "tkey": ln["tkey"] if j == 0 else None})
                off += len(p)
                acc += wpx(p)
        if n_wrap:
            self.lines = out
            log("[live] 长行折行：%d 行超宽被拆，%d → %d 行（单行上限 %.0fpx）"
                % (n_wrap, orig_n, len(out), cap))

    @staticmethod
    def _split_row(txt, cap, wpx):
        """把一行拆成若干行，每行宽度 <= cap。拉丁按空格断，中日文按字断。"""
        latin = sum(1 for c in txt if c.isascii() and c.isalpha())
        if latin and " " in txt.strip():
            toks = [t for t in txt.split(" ") if t]
            rows = _split_balanced(toks, " ", cap, wpx)
            if rows and all(wpx(r) <= cap for r in rows):
                return rows
            # 单个词自己就超宽 → 退回贪心 + 按字符硬拆
            rows, cur = [], ""
            for tk in toks:
                cand = tk if not cur else cur + " " + tk
                if cur and wpx(cand) > cap:
                    rows.append(cur)
                    cur = tk
                else:
                    cur = cand
            if cur:
                rows.append(cur)
            fin = []
            for r in rows:
                fin.extend([r] if wpx(r) <= cap else _hard_split(r, cap, wpx))
            return fin
        return _hard_split(txt, cap, wpx)

    def _fit_lyric_px(self):
        """歌词字号**全片统一**，装不下的行走横向滚动（§200，取代 §188 逐行缩字号）。

        字号曾被缩过两次，都是为了让超宽行「不出框」，但两次都输在同一件事上：
        观众对**字号突变**的敏感度远高于对**行被裁**的容忍度。
          · §182 全片按最长行缩 → 一行 66 字符把 58 行一起拖到 19px；
          · §188 改成逐行缩 → 只坏那一行，可那一行在同屏里明显小一档，
            366日 末句「別れているのにあなたの事ばかり」（16 全角，832px）被压到
            43px，旁边邻行 52px，一眼就看出来（2026-12-08 用户报「字体大小不统一」）。

        现在**一个字都不缩**：字号恒为预设 px，行距 / 译文缩放 / 内边距随之全片统一。
        超宽行保持原大，交给 `_draw_lyrics` 里本来就写好的「活动行按演唱进度向左
        滚动」把整句读完 —— 那正是 Apple Music / Spotify 的通行做法。
        """
        try:
            f = get_font(self.body_font, self.px * self.res, BASE_WEIGHT)
        except Exception:
            return
        # 活动行会按 SCALE_ACT 放大（1.14 倍），判「装不装得下」要按**放大后**的
        # 宽度算，否则量着 723 刚好、画出来 824，会被右缘淡出切掉半截。留 2px 余量。
        cap = (LYR_SAFE - 2.0) / (1.0 + SCALE_ACT)
        self._line_px = [self.px] * len(self.lines)
        self._line_k = [1.0] * len(self.lines)
        # 只做体检，不改字号：记下哪些行要靠滚动才能读完（供日志与验收核对）。
        self._roll_lines = []
        for i, ln in enumerate(self.lines):
            w = sum(f.getlength(c) for c in ln["text"]) / float(self.res)
            if w > cap:
                self._roll_lines.append((i, round(w, 1)))
        if not self.lines:
            return
        if self._roll_lines:
            _mw = max(w for _, w in self._roll_lines)
            log("[live] 歌词字号全片统一 %gpx：%d/%d 行超宽 → 横向滚动"
                "（最宽 %.0fpx = 列宽 %.0f%%）"
                % (self.px, len(self._roll_lines), len(self.lines),
                   _mw, 100.0 * _mw / LYR_W))
        else:
            log("[live] 歌词字号全片统一 %gpx：%d 行全部装框，无需滚动"
                % (self.px, len(self.lines)))

    # ------------------------------------------------------------------
    def prepare(self):
        j = self.job
        lrc_path = j.get("lrc")
        if not lrc_path or not os.path.exists(lrc_path):
            raise SystemExit("缺少歌词文件：%s" % lrc_path)
        with io.open(lrc_path, "r", encoding="utf-8") as f:
            lrc_text = f.read()
        self.lines = parse_lrc(lrc_text)
        if not self.lines:
            raise SystemExit("歌词为空：%s" % lrc_path)

        # 译文（可选，缺失不影响原文）
        self.trans = {}
        tr = j.get("trans")
        if tr and os.path.exists(tr):
            with io.open(tr, "r", encoding="utf-8") as f:
                for it in parse_lrc(f.read()):
                    self.trans[round(it["t"] * 100)] = it["text"]

        main_text = "".join(l["text"] for l in self.lines)
        lang = body_lang(main_text)
        # 封面衬线字体要按**标题**的语言选，不能按歌词：日文衬线（serif_jp）缺
        # 「银/摇/摆」这类简体专用字形，英文歌（歌词 lang=en）若沿用 serif_jp，
        # 中文标题会整片排成豆腐块（2026-12-06《在银河中孤独摇摆》实测）。
        _tl = title_lang(j.get("title") or "")
        if _tl == "en":
            _tl = lang                      # 纯英文标题：两套字库都能排，沿用歌词语言
        self.serif = "serif_sc" if _tl == "zh" else "serif_jp"   # 片头封面（海报语言，保留衬线）
        # 左下角曲名小标题也按**标题**语言取字库：它原先借用 body_font（歌词语言），
        # 英文歌就落到 sans_jp 上排中文曲名 → 「银/摇/摆」三个简体专用字变豆腐块
        # （2026-12-06《在银河中孤独摇摆》实测：封面修好了，角落这处漏改，§191 补）。
        self.title_font = "sans_sc" if _tl == "zh" else "sans_jp"
        self.sans = "sans_sc"
        # 歌词：粗体无衬线（A 方案）。日文歌用 JP 字形，中文歌用 SC 字形，同族同设计。
        self.body_font = "sans_sc" if lang == "zh" else "sans_jp"
        self.trans_font = "sans_sc"
        self._set_type(lang)
        self._wrap_long_lines()      # 先折行（§189），装不下才逐行缩字号兜底
        self._fit_lyric_px()
        log("[live] %d 行歌词 · 语言 %s（%gpx/行距 %g）· 译文 %d 行 · %.2fs"
            % (len(self.lines), lang, self.px, self.pitch, len(self.trans), self.duration))

        # 行时长（含长间奏兜底，与旧版一致）
        for i, ln in enumerate(self.lines):
            nxt = self.lines[i + 1]["t"] if i + 1 < len(self.lines) else self.duration
            est = 0.42 * len(ln["text"]) + 0.9
            ln["end"] = min(nxt, ln["t"] + max(est * 1.6, 1.2), self.duration)

        # 轨迹
        tk = j.get("track")
        if tk and os.path.exists(tk):
            with io.open(tk, "r", encoding="utf-8") as f:
                self.track = json.load(f)
            log("[live] 面部轨迹 %d 点（%s）"
                % (len(self.track.get("frames") or []), self.track.get("anchor")))

        self._build_gl()
        self._build_sprites()
        if self.cover_frames:
            self._build_cover()
        self._open_pipes()

    # ------------------------------------------------------------------
    def _build_gl(self):
        self.ctx = moderngl.create_standalone_context(require=330)
        log("[live] %s | %s" % (self.ctx.info["GL_RENDERER"], self.ctx.info["GL_VERSION"]))
        self.p_bg = self.ctx.program(vertex_shader=VS, fragment_shader=FS_BG)
        self.p_amb = self.ctx.program(vertex_shader=VS, fragment_shader=FS_AMB)
        self.p_small = self.ctx.program(vertex_shader=VS, fragment_shader=FS_SMALL)
        self.p_vid = self.ctx.program(vertex_shader=VS, fragment_shader=FS_VID)
        self.p_txt = self.ctx.program(vertex_shader=VS, fragment_shader=FS_TXT)
        self.p_sol = self.ctx.program(vertex_shader=VS, fragment_shader=FS_SOLID)
        self.p_img = self.ctx.program(vertex_shader=VS, fragment_shader=FS_IMG)

        self.vbo = {}
        self.vao = {}
        for name, prog in (("bg", self.p_bg), ("amb", self.p_amb), ("vid", self.p_vid),
                           ("txt", self.p_txt), ("sol", self.p_sol),
                           ("img", self.p_img), ("small", self.p_small)):
            buf = self.ctx.buffer(reserve=6 * 4 * 4, dynamic=True)
            self.vbo[name] = buf
            # FS_SOLID / FS_AMB 不采样纹理，in_uv 会被着色器优化掉，不能按 4 分量绑定
            # （FS_AMB 只读 1x1 的固定 uv，整套 v_uv 都被优化没了 → 绑 in_uv 会 KeyError）
            _pos_only = name in ("sol", "amb")
            fmt = "2f" if _pos_only else "2f 2f"
            attribs = ["in_pos"] if _pos_only else ["in_pos", "in_uv"]
            self.vao[name] = self.ctx.vertex_array(prog, [(buf, fmt, *attribs)])

        self.tex_y = self.ctx.texture((1920, 1080), 1)
        self.tex_uv = self.ctx.texture((960, 540), 2)
        for t in (self.tex_y, self.tex_uv):
            t.filter = (moderngl.LINEAR, moderngl.LINEAR)
            t.repeat_x = False
            t.repeat_y = False

        # u_res 是顶点着色器把设计坐标映射到 NDC 的唯一依据，四层都必须设；
        # 漏设会让 in_pos/0 变成 inf，图层静默消失（排查了半天）。
        for prog in (self.p_bg, self.p_amb, self.p_vid, self.p_txt, self.p_sol,
                     self.p_img, self.p_small):
            if "u_res" in prog:
                prog["u_res"].value = (SW, SH)      # 设计坐标，与输出分辨率解耦

        self.tex_env = self.ctx.texture((96, 54), 4)
        self.tex_env.filter = (moderngl.LINEAR, moderngl.LINEAR)
        self.tex_env.repeat_x = False
        self.tex_env.repeat_y = False
        self.fbo_env = self.ctx.framebuffer(color_attachments=[self.tex_env])

        # 环境色的平滑结果：1x1 双缓冲（渲染到自己的纹理不能同时采样，必须 ping-pong）。
        # 只在 GPU 内部搬运，没有回读，代价可忽略（§179）。
        self.tex_amb = [self.ctx.texture((1, 1), 4), self.ctx.texture((1, 1), 4)]
        for _t in self.tex_amb:
            _t.filter = (moderngl.NEAREST, moderngl.NEAREST)
            _t.repeat_x = False
            _t.repeat_y = False
        self.fbo_amb = [self.ctx.framebuffer(color_attachments=[_t]) for _t in self.tex_amb]
        self._amb_i = 0
        self._amb_ready = False

        self.tex_out = self.ctx.texture((self.W, self.H), 4)
        self.fbo = self.ctx.framebuffer(color_attachments=[self.tex_out])
        self.ctx.enable(moderngl.BLEND)
        self.ctx.blend_func = moderngl.SRC_ALPHA, moderngl.ONE_MINUS_SRC_ALPHA


    def _upload(self, mask: Image.Image):
        rgba = Image.merge("RGBA", (Image.new("L", mask.size, 255),) * 3 + (mask,))
        tex = self.ctx.texture(mask.size, 4, rgba.tobytes())
        tex.filter = (moderngl.LINEAR, moderngl.LINEAR)
        tex.repeat_x = False
        tex.repeat_y = False
        return tex

    def _build_sprites(self):
        """每行：原文（含 5 档模糊）+ 译文。逐字 x 供卡拉 OK 填充。

        字体迁移自 A 方案：**粗体无衬线**（Noto Sans / 700），日文歌走 JP 版、
        中文歌走 SC 版（同设计的一族字，字形语言一致）。译文用同族 500，
        只靠字号与字重分主次，不换字族 —— 这是「原文与译文统一风格」的落点。

        几何口径（§167）：全部用 em_mask 的固定 em 框 —— 所有行画布一样高、
        基线在固定位置；行位置在这里**一次性累加**成 tops[]，绘制时只查表，
        不再用 `i × 行高`（那要求每行同高，一旦有的行带译文、有的不带就出现大洞）。
        """
        t0 = time.time()
        self.sprites = []
        # 模糊档位：上限压到 BLUR_MAX —— 旧版 12px 会把远处的字糊成灰块，
        # 字形边缘完全消失，看着像「字变小了/行距变紧了」，是「间距不匀」的一大来源。
        blur_levels = (0.0, BLUR_MAX * 0.25, BLUR_MAX * 0.5, BLUR_MAX * 0.75, BLUR_MAX)
        _lpx = getattr(self, "_line_px", None) or []
        for i, ln in enumerate(self.lines):
            # 字号全片统一（§200）：`_line_px` 恒等于预设 px，不再逐行收敛。这里保留
            # 查表写法，是为了「若将来某行必须特例」只改 `_fit_lyric_px` 一处即可。
            px_i = _lpx[i] if i < len(_lpx) else self.px
            pad_i = PAD_EM * (px_i / self.px)
            sp = {"i": i, "t": ln["t"], "end": ln["end"], "words": ln["words"],
                  "xs": None, "w": 0, "h": 0, "blurs": [], "px": px_i, "pad": pad_i}
            img, w, h, xs, base, asc, em = em_mask(
                ln["text"], self.body_font, px_i, BASE_WEIGHT, pad=pad_i, ss=2.0)
            sp["w"], sp["h"], sp["xs"] = w, h, xs
            sp["base"], sp["asc"], sp["em"] = base, asc, em
            # 本行墨迹底相对基线（正向量）。用 getbbox 取真实像素范围 —— 不能用
            # `desc`（em 框降部）代替：字体的降部是「留给所有字」的槽位，而这一行
            # 实际有没有压下来，只有量墨迹才知道（这行是「银河」还是「pace,」）。
            _ss = img.size[1] / h if h else 2.0
            _bb = img.getbbox()
            sp["desc"] = (max(0.0, (_bb[3] - 1) / _ss - base)) if _bb else 0.0
            sp["blurs"] = [self._upload(img if b <= 0.01 else
                                        img.filter(ImageFilter.GaussianBlur(b * 2.0)))
                           for b in blur_levels]
            # 折行后的子行：第一子行带 tkey，其余 tkey=None 是「这一行不配译文」的
            # **明确**指令（§189）。不能用 `or` 回退成按行时间反查 —— 折开的每行
            # 都会因此挂上同一句译文（2026-12-06《希望有羽毛和翅膀》实测）。
            _tk = ln["tkey"] if "tkey" in ln else round(ln["t"] * 100)
            tr = self.trans.get(_tk) if _tk else None
            if tr:
                # 译文与原文**同一套模糊档位**：5 档各烘一张，绘制时按原文当前的
                # 档位取同一张 —— 这就是「同步虚化」的实现方式（不是叠加滤镜）。
                _tk = px_i / self.px
                tr_px_i = self.tr_px * _tk
                tpad_i = PAD_TR * _tk
                ti, tw, th, _, tbase, tasc, tem = em_mask(
                    tr, self.trans_font, tr_px_i, TRANS_WEIGHT, pad=tpad_i, ss=2.0)
                sp["tpad"] = tpad_i
                sp["tr"] = self._upload(ti)
                sp["tr_blurs"] = [self._upload(ti if b <= 0.01 else
                                               ti.filter(ImageFilter.GaussianBlur(b * 2.0)))
                                  for b in blur_levels]
                sp["tw"], sp["th"] = tw, th
                sp["tr_base"], sp["tr_asc"], sp["tr_em"] = tbase, tasc, tem
                # 译文墨迹顶（相对**译文基线**，负数）。译文自身的字高随内容变：
                # 一句以「加快步伐」开头 vs 以「the」开头，墨迹顶差 5px 上下，
                # 所以间隙必须按实测算，不能拿 asc 顶替。
                _tss = ti.size[1] / th if th else 2.0
                _bbt = ti.getbbox()
                sp["tr_top"] = ((_bbt[1]) / _tss - tbase) if _bbt else -tasc
                # 本行译文基线相对原文基线的下移量（§194）：保证「原文墨迹底 →
                # 译文墨迹顶」至少 TR_MIN_GAP。两项必须算进去，漏一项就还是会压：
                #   ① 原文降部随**活动行放大**一起变深（×1.14）；
                #   ② 放大是围绕 em 框中心做的，基线本身也被推低 SCALE_ACT×(asc−em/2)。
                _shift = SCALE_ACT * max(0.0, asc - em * 0.5)
                _need = (sp["desc"] * (1.0 + SCALE_ACT) + _shift
                         + TR_MIN_GAP - sp["tr_top"])
                # 下界锁在 TR_DY：译文只会被降部往下推，绝不因为「译文本身很矮」
                # 反而往上蹭到原文身上（那也是重叠，只是方向相反）。
                sp["tdy"] = max(TR_DY, _need)
            self.sprites.append(sp)

        # 行位：原文 em 顶边（设计坐标，未滚动）。带译文的那一行推进多 TR_EXTRA。
        # 行距按**本行字号**等比缩：字号统一后系数恒为 1，写法保留是为了特例时不必
        # 再改这里 ——「行距 / 字号」恒定，整列节奏才不忽紧忽松（§188 / §200）。
        self.tops = []
        self.unit_h = []
        y = 0.0
        for sp in self.sprites:
            self.tops.append(y)
            _k = sp.get("px", self.px) / self.px
            adv = (self.pitch + (TR_EXTRA if sp.get("tr") else 0.0)) * _k
            self.unit_h.append(adv)
            y += adv
        # 固定文案
        # 底栏歌名与歌词同一套粗体，整片只有一个「字体声音」；
        # 但字库按**标题**语言选（title_font），不能直接用歌词的 body_font（§191）。
        self.tex_title = self._label(self.job.get("title") or "", self.title_font, TITLE_PX, 800, 16)
        self.tex_artist = self._label_b(self._artist_line(), self.sans, LABEL_PX, 300)
        self.tex_vocal = self._label_b(self._vocal_line(), self.sans, LABEL_PX, 300)
        self.tex_clock = self._label("00:00", self.sans, CLOCK_PX, 400, 8)
        self.tex_total = self._label(self._fmt_dur(self.duration), self.sans, CLOCK_PX * 0.66, 300, 8)
        # 左下角档案标签：专辑 / 发行年，**横排**在 vocal 行右侧（缺一项只画一项，
        # 都缺整块不出现，§178）。纵向第三、四行会把整块压到进度条上，横排则不占行高。
        _alb = (self.job.get("album") or "").strip()
        _ayr = self.job.get("albumYear")
        _meta = []
        if _alb:
            _meta.append(("专辑", "《%s》" % _alb))
        if _ayr:
            _meta.append(("发行", str(_ayr)))
        self.tex_meta = (self._credit_line(_meta, gap_lv=FOOT_META_GAP_LV,
                                           gap_pair=FOOT_META_GAP_IN)
                         if _meta else None)
        self.tex_head = self._build_head()
        log("[live] 歌词纹理 %d 行（%.1fs）" % (len(self.sprites), time.time() - t0))

    def _label(self, text, kind, px, weight, pad):
        if not text:
            return None
        img, w, h, _ = text_mask(text, kind, px, weight, pad=pad, ss=2.0)
        return {"tex": self._upload(img), "w": w, "h": h}

    def _label_b(self, text, kind, px, weight, pad=8.0):
        """em 框版本的小标签：画布高度恒定、基线固定，且带**墨迹边缘**坐标。

        与 `_label` 的区别有两处：
          ① 裁切口径：text_mask 按 ink bbox 裁，每段框高不同，左上角对齐时基线会漂
             （「2011」比「发行」高 2.5 设计px）；em_mask 的框高/基线位置与文字内容无关。
          ② 返回 `ink_l` / `ink_r`（墨迹左/右缘相对精灵左上角）。**排版必须用这两个数，
             不能用字宽**：`《》` 这类全角标点自带 3~4px 侧边空白，按字宽累加时
             「《仰望》」前的间隙会变成 13.5、「发行」前变成 28.5 —— 设定 7 和 21 全失准。
        """
        if not text:
            return None
        img, w, h, _, base, asc, em = em_mask(text, kind, px, weight, pad=pad, ss=2.0)
        arr = np.asarray(img)
        cols = np.where(arr.max(axis=0) > 8)[0]
        if len(cols):
            ink_l, ink_r = cols.min() / 2.0, cols.max() / 2.0 + 0.5
        else:
            ink_l = ink_r = pad
        return {"tex": self._upload(img), "w": w, "h": h, "base": base,
                "em": em, "ink_l": ink_l, "ink_r": ink_r}

    def _credit_line(self, pairs, gap_lv=7.0, gap_pair=21.0):
        """档案标签行：一组「标签 + 值」，标签压暗、值抬亮（唱片内页的字段感）。

        返回 [{s:精灵, x:相对偏移, a:alpha}]，x 已经按「去内边距后的墨迹右缘」累加，
        所以 `专辑` 挨着 `《仰望》`、`发行` 挨着 `2011`，两组之间留 gap_pair 的呼吸 ——
        直接把精灵贴着摆会因为每个精灵自带 8px 透明内边距而多出一倍的死缝。
        """
        parts, cx = [], 0.0
        for lab, val in pairs:
            for text, weight, alpha, gap in ((lab, 300, 0.34, gap_lv),
                                             (val, 400, 0.62, gap_pair)):
                if not text:
                    continue
                s = self._label_b(text, self.sans, LABEL_PX, weight)
                if not s:
                    continue
                # x 是「精灵左上角」= 目标墨迹左缘 − 该精灵自己的左侧墨迹偏移。
                # 用 ink 而不是字宽，标点自带的全角空白才不会偷偷撑开间隙。
                parts.append({"s": s, "x": cx - s["ink_l"], "a": alpha})
                cx += (s["ink_r"] - s["ink_l"]) + gap
        return parts or None

    def _label_tracked(self, text, kind, px, weight, track=0.0, pad=8.0, ss=2.0):
        """带字距的小标签（刊头文字）。text_mask 不做 tracking，这里逐字排。"""
        if not text:
            return None
        fpx = max(4, int(round(px * ss)))
        ppad = pad * ss
        font = get_font(kind, fpx, weight)
        dummy = ImageDraw.Draw(Image.new("L", (4, 4)))
        bbox = dummy.textbbox((0, 0), text, font=font)
        adv = [float(font.getlength(c)) for c in text]
        gap = track * fpx
        w = sum(adv) + gap * max(0, len(text) - 1) + ppad * 2
        h = max(1.0, bbox[3] - bbox[1] + ppad * 2)
        img = Image.new("L", (max(1, int(round(w))), max(1, int(round(h)))), 0)
        d = ImageDraw.Draw(img)
        cx, base = ppad - bbox[0], ppad - bbox[1]
        for c, a in zip(text, adv):
            d.text((cx, base), c, font=font, fill=255)
            cx += a + gap
        return {"tex": self._upload(img), "w": img.size[0] / ss, "h": img.size[1] / ss}

    def _build_head(self):
        """歌词栏刊头：编号 + 栏目名。

        `01 / LYRICS` 比「LYRICS / 歌词」多一个段落序号——右边那条刻度标尺正好
        给出「第几段、整首多长」的量感；数字是结构信息，不是装饰字（§167）。
        """
        return self._label_tracked("01 / LYRICS", "sans_sc", 15.0, 500,
                                   track=0.34, pad=6.0)

    # ---------------- 片头封面 ----------------
    def _fit_px(self, text, kind, weight, max_w, track=0.0):
        """二分求字号：让整行宽度正好吃满 max_w（设计像素）。换歌换标题都自动适配。"""
        lo, hi = 8.0, 900.0
        for _ in range(26):
            mid = (lo + hi) * 0.5
            f = get_font(kind, mid * self.res, weight)
            w = sum(f.getlength(c) for c in text) + track * mid * max(0, len(text) - 1)
            if w > max_w * self.res:
                hi = mid
            else:
                lo = mid
        return lo

    def _build_cover(self):
        """封面 = 两张整帧 RGBA（底 + 字），各上传一次；每帧只画两个 quad。

        设计取向：**不是信息卡，是海报**。歌名吃满左侧 80% 宽度当主标题，
        右上一枚几乎看不见的「月」当视觉落点，其余全是留白与发丝线。
        裁切标记、印刷边线是版式语言，不是装饰堆砌。
        """
        t0 = time.time()
        r = self.res
        W, H = self.W, self.H
        rng = np.random.default_rng(20261128)
        xs = np.linspace(0.0, 1.0, W, dtype=np.float32)[None, :]
        ys = np.linspace(0.0, 1.0, H, dtype=np.float32)[:, None]

        # ---- 底：近黑，上冷下暖（黎明前的地平线），一团暖光 + 一枚"月"
        img = np.empty((H, W, 3), np.float32)
        img[:] = np.array([6, 6, 10], np.float32)
        img += (np.array([11, 10, 17], np.float32) - np.array([6, 6, 10], np.float32)) * (1.0 - ys)[..., None]
        img += (np.array([21, 13, 18], np.float32) - np.array([6, 6, 10], np.float32)) * (ys ** 1.7)[..., None]
        # 地平线上的一团暖光（很轻，只为了不「死黑」）
        g = np.exp(-((((xs - 0.66) / 0.55) ** 2 + ((ys - 0.88) / 0.30) ** 2) * 2.4))[..., None]
        img += g * np.array([232, 164, 182], np.float32) * (52.0 / 255.0)
        # 左上一点冷光，和暖光对着压出层次
        g = np.exp(-((((xs - 0.14) / 0.38) ** 2 + ((ys - 0.06) / 0.30) ** 2) * 3.0))[..., None]
        img += g * np.array([110, 140, 205], np.float32) * (20.0 / 255.0)
        # 右上一点极淡的冷光（不做圆盘：硬边圆在纯黑上会像脏点，只用散射）
        md = np.sqrt((xs - 0.80) ** 2 + ((ys - 0.22) * (SW / SH)) ** 2)
        img += np.exp(-(md / 0.18) ** 2)[..., None] * np.array([248, 246, 242], np.float32) * 0.055
        # 颗粒 + 暗角
        img += rng.normal(0.0, 2.3, (H, W, 1)).astype(np.float32)
        vg = np.exp(-(((xs - 0.5) ** 2) * 2.4 + ((ys - 0.5) ** 2) * 2.8))
        img *= (0.55 + 0.45 * vg)[..., None]
        bg = Image.fromarray(np.clip(img, 0, 255).astype(np.uint8), "RGB").convert("RGBA")

        # ---- 字层：主标题 + 双语副题 + 底栏 + 印刷标记
        ty = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        d = ImageDraw.Draw(ty, "RGBA")
        ink = (242, 236, 230)
        acc = (232, 164, 182)
        ML, MR = 132.0, 1788.0                     # 版心左右边线
        title = (self.job.get("title") or "").strip()

        def tracked(text, x, y, px, weight, kind, color, track=0.0):
            f = get_font(kind, px * r, weight)
            cx = x * r
            for ch in text:
                d.text((cx, y * r), ch, font=f, fill=color, anchor="la")
                cx += f.getlength(ch) + track * px * r
            return cx

        def tw(text, px, weight, kind, track=0.0):
            f = get_font(kind, px * r, weight)
            return sum(f.getlength(c) for c in text) + track * px * r * max(0, len(text) - 1)

        def rect(x0, y0, x1, y1, color):
            d.rectangle([min(x0, x1) * r, min(y0, y1) * r,
                         max(x0, x1) * r, max(y0, y1) * r],
                        fill=color)

        # 印刷裁切标记（四角，极细）
        cm = 30.0
        for cx, sx in ((46.0, 1), (SW - 46.0, -1)):
            for cy, sy in ((46.0, 1), (SH - 46.0, -1)):
                rect(cx, cy, cx + sx * cm, cy + 0.5, (242, 236, 230, 58))
                rect(cx, cy, cx + 0.5, cy + sy * cm, (242, 236, 230, 58))
        # 右侧印刷边线 + 顶部横向发丝线
        rect(MR, 96, MR + 0.5, 984, (242, 236, 230, 26))
        rect(ML, 150, MR - 40, 150.5, (242, 236, 230, 42))
        # 品牌小方块 + 拉丁标题行
        rect(ML, 104, ML + 9, 113, acc + (235,))
        latin = (self.job.get("romaji") or "").strip().upper()
        if not latin:
            latin = "MUSIC VIDEO"
        tracked(latin, ML + 20, 99.0, 19.0, 400, "sans_sc", (242, 236, 230, 205), track=0.30)

        # 主标题：**拆两行**，左齐 + 第二行缩进。行距按**墨迹**算，不按 em 算：
        # 这个字体的墨迹从 ascender 下方 0.35em 才起笔，按 em 排会压在一起（踩过）。
        tpx = 0.0
        if title:
            # 断行：中日文按 40% 字数断；拉丁标题只在空格处断，单个单词绝不拆开
            # （规则与回归见 split_title_lines / tests/test_title_split.py）。
            _fit_title = lambda s: self._fit_px(s, self.serif, 900, 780.0, track=-0.02)
            _rows = split_title_lines(title, _fit_title)
            l1 = _rows[0]
            l2 = _rows[1] if len(_rows) > 1 else ""
            # 字号按**两行里更宽的那行**收敛：只量 l2 会让更长的 l1 溢出画心。
            px = min(self._fit_px(l2 or l1, self.serif, 900, 780.0, track=-0.02),
                     self._fit_px(l1, self.serif, 900, 780.0, track=-0.02),
                     280.0)
            tpx = px

            def ink_box(s):
                f = get_font(self.serif, px * r, 900)
                tops, bots = [], []
                for ch in s:
                    bb = f.getbbox(ch)
                    tops.append(bb[1] / r)
                    bots.append(bb[3] / r)
                return min(tops), max(bots)

            t1, b1 = ink_box(l1)
            ty_top = 214.0
            tracked(l1, ML - 2.0, ty_top, px, 900, self.serif, ink + (252,), track=-0.02)
            block_b = ty_top + b1
            if l2:
                t2, b2 = ink_box(l2)
                y2 = ty_top + b1 + (px * 0.055 - t2) * 1.0   # 上一行墨底 → 下一行墨顶 + 极小间隙
                tracked(l2, ML + 34.0, y2, px, 900, self.serif, ink + (252,), track=-0.02)
                block_b = y2 + b2
            # 中文译名：小一号、字距拉开，左侧一枚品牌色小方块做行首符
            zh = (self.job.get("title_zh") or "").strip()
            if zh:
                zy = block_b + 40.0
                rect(ML, zy + 16.0, ML + 7, zy + 23.0, acc + (235,))
                tracked(zh, ML + 24.0, zy, 44.0, 300, "serif_sc",
                        (242, 236, 230, 198), track=0.34)
                block_b = zy + 52.0
            # 主标题右侧：一条横向发丝线（把右上角的空白"钉"住）
            rect(1000, 556, MR, 556.5, (242, 236, 230, 40))
            rect(1000, 553, 1006, 559, acc + (215,))
            # 超大号**空心**回声：整字一横排、从右缘切出去，只留轮廓。
            # 实心主标题在左下、空心回声在右上 → 画面成对角线，右半张不再是死白。
            if len(title) >= 3:
                gpx = min(self._fit_px(title, self.serif, 900, 1180.0, track=-0.02), 340.0)
                gf = get_font(self.serif, gpx * r, 900)
                gx = 1030.0 * r
                for ch in title:
                    d.text((gx, 176.0 * r), ch, font=gf, fill=(0, 0, 0, 0),
                           anchor="la", stroke_width=max(1, int(1.5 * r)),
                           stroke_fill=(242, 236, 230, 40))
                    gx += gf.getlength(ch) - 0.02 * gpx * r
            # 右下：日期 + 拉丁行（与左下 meta 对称）
            dt0 = (self.job.get("footerRight") or "").strip()
            if dt0:
                wdt = tw(dt0, 19.0, 400, "sans_sc", track=0.22) / r
                tracked(dt0, MR - wdt, 914.0, 19.0, 400, "sans_sc",
                        (242, 236, 230, 150), track=0.22)
            if latin:
                wl = tw(latin, 17.0, 400, "sans_sc", track=0.26) / r
                tracked(latin, MR - wl, 950.0, 17.0, 400, "sans_sc",
                        (242, 236, 230, 110), track=0.26)

        # 底栏：original / vocal / 日期
        a = (self.job.get("artist") or "").strip()
        tracked(("original  " + a) if a else "", ML, 916.0, 19.0, 400, "sans_sc",
                (242, 236, 230, 172), track=0.10)
        v = (self.job.get("vocal") or "").strip()
        dt = (self.job.get("footerRight") or "").strip()
        meta = "   ".join(x for x in ("vocal  " + v if v else "", dt) if x)
        tracked(meta, ML, 952.0, 19.0, 400, "sans_sc", (242, 236, 230, 118), track=0.10)

        def upload(im):
            tex = self.ctx.texture((W, H), 4, im.tobytes())
            tex.filter = (moderngl.LINEAR, moderngl.LINEAR)
            tex.repeat_x = False
            tex.repeat_y = False
            return tex

        self.tex_cover_bg = upload(bg)
        self.tex_cover_ty = upload(ty)
        log("[live] 片头封面 %.2fs（%d 帧）· 主标题 %.0fpx（%.1fs）"
            % (self.cover_sec, self.cover_frames, tpx, time.time() - t0))

    # ---------------- 右侧版面装饰 ----------------
    def _draw_img(self, tex, x, y, w, h, alpha):
        p = self.p_img
        p["u_tex"].value = 0
        p["u_alpha"].value = float(alpha)
        tex.use(0)
        self._quad("img", x, y, w, h)

    def _artist_line(self):
        a = (self.job.get("artist") or "").strip()
        return ("original · " + a) if a else ""

    def _vocal_line(self):
        v = (self.job.get("vocal") or "").strip()
        d = (self.job.get("footerRight") or "").strip()
        if v and d:
            return "vocal %s · %s" % (v, d)
        return ("vocal " + v) if v else d

    @staticmethod
    def _fmt_dur(s):
        s = max(0, int(round(s)))
        return "%02d:%02d" % (s // 60, s % 60)

    # ------------------------------------------------------------------
    PIPE_TIMEOUT = 90.0

    def _open_pipes(self):
        ff = os.environ.get("FFMPEG_BIN") or "ffmpeg"
        if not os.path.exists(ff):
            ff = "ffmpeg"
        self.ff = ff
        self.body_frames = round(self.duration * self.fps)
        self.pad_frames = round(self.head_pad * self.fps)
        self.expected = self.body_frames - self.pad_frames
        if self.expected < 1 or self.pad_frames < 0:
            raise ValueError("非法解码帧数")
        dur = self.duration + 2.0
        self.dec = subprocess.Popen(
            [ff, "-xerror", "-v", "error", "-ss", "%.3f" % self.cut_start, "-t", "%.3f" % dur,
             "-hwaccel", "cuda", "-hwaccel_output_format", "cuda", "-i", self.src,
             "-vf", "scale_cuda=1920:1080,fps=%d,hwdownload,format=nv12" % self.fps,
             "-frames:v", str(self.expected), "-pix_fmt", "nv12", "-f", "rawvideo", "-"],
            stdout=subprocess.PIPE)
        log("[live] 解码：NVDEC 1920x1080@%d（片段 %.1fs）" % (self.fps, dur))
        self.channels = 4 if os.getenv("LIVE_RGBA") == "1" else 3
        self.enc = subprocess.Popen(self._encoder_command(ff), stdin=subprocess.PIPE, bufsize=0)
        log("[live] 编码：NVENC %dx%d@%d %s %.1f Mbps"
            % (self.W, self.H, self.fps, self.preset, self.bitrate / 1e6))
        self._start_workers()

    def _encoder_command(self, ff):
        # Alpha is needed during compositing only. Keep rawvideo tightly packed.
        return [ff, "-y", "-v", "error", "-stats",
             "-f", "rawvideo", "-pix_fmt", "rgb24" if self.channels == 3 else "rgba",
             "-s", "%dx%d" % (self.W, self.H),
             "-r", str(self.fps), "-i", "pipe:0",
             "-vf", "vflip",
             "-c:v", "h264_nvenc", "-preset", self.preset, "-tune", "hq",
             # spatial-aq：把码率从「高方差区」匀一点给「低方差平坦区」。背景是一整块
             # 暗场渐变（方差极低），不开 AQ 时编码器会把它当成"不值得花码率"的区域，
             # 直接量化成一块块同色 —— 着色器里的抖动加得再对，也会在这一步被抹平。
             "-spatial-aq", "1", "-aq-strength", "12", "-temporal-aq", "1",
             "-b:v", str(self.bitrate), "-maxrate", str(int(self.bitrate * 1.03)),
             "-bufsize", str(int(self.bitrate * 2)), "-rc", "cbr",
             "-profile:v", "high", "-level", "5.2", "-pix_fmt", "yuv420p",
             "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709",
             "-color_range", "tv",
             "-bsf:v", "h264_metadata=colour_primaries=1:transfer_characteristics=1:"
             "matrix_coefficients=1",
             "-movflags", "+faststart", "-an", self.out]

    def _start_workers(self):
        self.fsize = 1920 * 1080
        self.csize = 960 * 540 * 2
        # Overlap the blocking pipe write with drawing, using bounded buffers.
        self._bufs = [bytearray(self._frame_bytes()) for _ in range(max(1, int(os.environ.get("LIVE_BUFS") or 3)))]
        self._free = queue.Queue()
        for b in self._bufs:
            self._free.put(b)
        self._work = queue.Queue(maxsize=2)
        self._decoded = queue.Queue(maxsize=3)
        self._reader = threading.Thread(target=self._reader_loop, daemon=True)
        self._reader.start()
        self._writer = threading.Thread(target=self._writer_loop, daemon=True)
        self._writer.start()

    def _frame_bytes(self):
        return self.W * self.H * self.channels

    def _exchange(self, q, *send):
        deadline = time.monotonic() + self.PIPE_TIMEOUT
        while not self._stop.is_set():
            if self._error:
                raise RuntimeError("FFmpeg 管道故障") from self._error
            for proc in (self.dec, self.enc):
                if proc.poll() not in (None, 0):
                    raise RuntimeError("FFmpeg 异常退出 rc=%s" % proc.returncode)
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError("FFmpeg 管道超时")
            try:
                if send:
                    return q.put(send[0], timeout=min(.2, left))
                return q.get(timeout=min(.2, left))
            except (queue.Full, queue.Empty):
                continue
        raise RuntimeError("管道已停止")

    def _reader_loop(self):
        try:
            for _ in range(self.expected):
                y = self.dec.stdout.read(self.fsize)
                c = self.dec.stdout.read(self.csize)
                if len(y) != self.fsize or len(c) != self.csize:
                    raise EOFError("解码提前结束或帧不完整")
                self._exchange(self._decoded, (y, c))
                self.decoded += 1
        except Exception as exc:
            self._error = exc

    def _writer_loop(self):
        try:
            while True:
                buf = self._exchange(self._work)
                if buf is None:
                    return
                view = memoryview(buf)
                while view:
                    n = self.enc.stdin.write(view)
                    if not n:
                        raise BrokenPipeError("编码器停止接收数据")
                    view = view[n:]
                self.written += 1
                self._free.put(buf)
        except Exception as exc:
            self._error = exc

    def _finish(self, frames):
        self._exchange(self._work, None)
        for worker in (self._reader, self._writer):
            worker.join(self.PIPE_TIMEOUT)
            if worker.is_alive():
                raise TimeoutError("FFmpeg 线程未退出")
        if self._error:
            raise RuntimeError("管道读写失败") from self._error
        self.enc.stdin.close()
        for name, proc in (("解码", self.dec), ("编码", self.enc)):
            rc = proc.wait(timeout=self.PIPE_TIMEOUT)
            if rc:
                raise RuntimeError("%s异常退出 rc=%d" % (name, rc))
        if self.decoded != self.expected or self.written != frames:
            raise RuntimeError("解码或编码帧数不符")
        probe = os.environ.get("FFPROBE_BIN") or "ffprobe"
        count = subprocess.check_output(
            [probe, "-v", "error", "-select_streams", "v:0", "-show_entries",
             "stream=nb_frames", "-of", "csv=p=0", self.out], timeout=self.PIPE_TIMEOUT)
        if int(count.strip()) != frames:
            raise RuntimeError("成片实际帧数与预期不符")

    def _cleanup(self):
        self._stop.set()
        procs = [p for p in (getattr(self, "dec", None), getattr(self, "enc", None)) if p]
        for proc in procs:
            with suppress(OSError):
                if proc.poll() is None:
                    proc.kill()
        for proc in procs:
            with suppress(OSError, subprocess.TimeoutExpired):
                proc.wait(timeout=5)
        for name, pipe in (("_reader", "stdout"), ("_writer", "stdin")):
            worker = getattr(self, name, None)
            if worker and worker.ident is not None:
                worker.join(timeout=5)
                if worker.is_alive():
                    continue  # never close a buffered stream locked by a stuck reader
            for proc in procs:
                stream = getattr(proc, pipe, None)
                if stream:
                    with suppress(OSError):
                        stream.close()
        if getattr(self, "ctx", None):
            self.ctx.release()

    def _track_xy(self, t):
        """面部锚点（源视频 1920 坐标）。线性插值 + 目标位置平滑。"""
        if not self.track:
            return 960.0, 430.0
        fr = self.track.get("frames") or []
        if not fr:
            return 960.0, 430.0
        k = self.track.get("proc_w") or 1280.0
        scale = 1920.0 / k
        tf = t - self.head_pad                     # 轨迹时间轴 = cut 起点（LRC 含 pad）
        tf = max(0.0, tf)
        n = len(fr)
        i = min(n - 1, max(0, int(tf * (self.track.get("fps") or 4.0))))
        f = fr[i]
        return f.get("sx", f["x"]) * scale, f.get("sy", f["y"]) * scale

    def _update_motion(self, t):
        """旧版 Apple Music 动效状态机（参数逐条对齐 gpu_render._update_motion）。"""
        n = len(self.sprites)
        if n == 0:
            return -1
        idx = -1
        for i, sp in enumerate(self.sprites):
            if t >= sp["t"]:
                idx = i
            else:
                break
        raw = idx
        if idx < 0:
            idx = 0
        # 目标位移查 tops[]（逐行累计行位），不再用 idx × 固定行高
        target = self.tops[idx] - FOCAL_Y
        self.scrollY += (target - self.scrollY) * min(1.0, self.dt * 5.5)
        for i, sp in enumerate(self.sprites):
            tg = 1.0 if i == raw else 0.0
            k = 11.0 if tg > sp.get("act", 0.0) else 5.0
            sp["act"] = sp.get("act", 0.0) + (tg - sp.get("act", 0.0)) * min(1.0, self.dt * k)
            if raw < 0:
                # 开唱前：第一行摆在焦点位、给 0.70 的预告亮度（比任何已唱行亮、
                # 又不到满亮），等第一句真的唱出来再逐字点亮。
                # §184（推翻 §183 的「长前奏不预亮」）：前奏是片子的正文部分，
                # 一进正片就该有歌词可读；旧版乘 PREHEAT_SEC 系数后，25s 前奏里
                # 前 22s 整列 alpha=0，右侧一片空白。改为全程常显，只留 0.4s 淡入，
                # 免得切出封面时硬闪。
                _tc = t          # 入参已是正片时间（双重 head_pad 平移修复后）
                _fin = 1.0 if _tc <= 0 else min(1.0, _tc / LYR_PREHEAT_FADE)
                base = (0.70 if i == 0 else 0.20 + 0.30 * math.exp(-i / 1.7)) * _fin
            elif i < idx:
                base = 0.30
            elif i == raw:
                base = 1.0
            else:
                d = i - idx
                base = 0.20 + 0.30 * math.exp(-(d - 1) / 1.7)
            sp["bs"] = sp.get("bs", base)
            sp["bs"] += (base - sp["bs"]) * min(1.0, self.dt * 11.0)
            # 景深梯度：当前行 0；已唱行也回到 0（读过的句子该是清楚的灰）；
            # 未唱行按距离 1.6→BLUR_MAX 递增 —— 上限压到 6.4，远景只是「软」不是「糊」。
            bt = 0.0 if i <= idx else min(BLUR_MAX, 1.4 + 1.4 * (i - idx - 1))
            sp["bl"] = sp.get("bl", bt)
            sp["bl"] += (bt - sp["bl"]) * min(1.0, self.dt * (12.0 if i == raw else 5.5))
        return raw

    def _fill_px(self, sp, t):
        """已唱到的纹理像素 x（与 sp["xs"] 同系）。"""
        xs = sp["xs"]
        if not xs:
            return 0.0
        n = len(xs)
        words = [w for w in (sp.get("words") or [])]
        if words and len(words) == n and None not in words and max(words) - min(words) > 0.05:
            j = 0
            for k in range(n):
                if words[k] is not None and words[k] <= t:
                    j = k
                elif words[k] is not None:
                    break
            T0 = words[j]
            T1 = words[j + 1] if j + 1 < n and words[j + 1] is not None else sp["end"]
            f = 0.0 if T1 <= T0 else max(0.0, min(1.0, (t - T0) / (T1 - T0)))
            x0 = xs[j]
            x1 = xs[j + 1] if j + 1 < n else xs[j] + sp.get("px", self.px) * 0.6
            return x0 + (x1 - x0) * f
        s, e = sp["t"], sp["end"]
        f = 0.0 if e <= s else max(0.0, min(1.0, (t - s) / (e - s)))
        return xs[0] + (xs[-1] + sp.get("px", self.px) * 0.6 - xs[0]) * f

    # ------------------------------------------------------------------
    def _update_amb(self):
        """96x54 环境帧 → 1 个像素的整体色调，并做时间平滑（§179）。

        必须紧跟 `small` pass 之后、`bg` pass 之前调用：前者产出环境帧，
        后者要读平滑结果。用双缓冲是因为渲染目标不能同时当采样源。
        """
        cur, nxt = self._amb_i, 1 - self._amb_i
        self.fbo_amb[nxt].use()
        self.ctx.clear(0.0, 0.0, 0.0, 1.0)
        pa = self.p_amb
        pa["u_bg"].value = 0
        pa["u_prev"].value = 1
        # 首帧没有历史可比，直接吃原值 —— 否则片头前 0.3s 背景会从纯黑里爬起来
        pa["u_k"].value = 1.0 if not self._amb_ready else AMB_SMOOTH_K
        self.tex_env.use(0)
        self.tex_amb[cur].use(1)
        self._quad("amb", 0, 0, SW, SH)
        self._amb_i = nxt
        self._amb_ready = True

    def _quad(self, name, x, y, w, h):
        if name in ("sol", "amb"):
            arr = np.array([x, y, x + w, y, x, y + h,
                            x, y + h, x + w, y, x + w, y + h], dtype="f4")
        else:
            arr = np.array([x, y, 0, 0, x + w, y, 1, 0, x, y + h, 0, 1,
                            x, y + h, 0, 1, x + w, y, 1, 0, x + w, y + h, 1, 1], dtype="f4")
        self.vbo[name].write(arr.tobytes())
        self.vao[name].render(moderngl.TRIANGLES)

    def _draw_tex(self, tex_info, x, y, w, h, color, fill=None, fadex=None, tint=None, fader=None):
        p = self.p_txt
        p["u_tex"].value = 0
        p["u_amb"].value = 1
        tex_info["tex"].use(0)
        self.tex_env.use(1)          # 墨色色相取自这一帧的环境色（零回读，纯 GPU 取色）
        p["u_tint"].value = float(INK_TINT if tint is None else tint)
        p["u_color"].value = color
        if fill is None:
            p["u_fill"].value = (-1.0, 1.0, 1.0, 0.0)
        else:
            p["u_fill"].value = (fill[0], fill[1], fill[2], 0.0)
        p["u_fade_l"].value = fadex if fadex else (0.0, 0.0)
        p["u_fade_r"].value = fader if fader else (0.0, 0.0)
        p["u_size"].value = (w, h)
        self._quad("txt", x, y, w, h)

    def _tex_shadowed(self, tex_info, x, y, w, h, color, rings=None):
        """带柔和投影的贴字：先铺两圈暗色，再落正字。

        左下角曲名压在直播画面上，而实况画面这半边经常是亮桌面/浅色物体 ——
        纯白字直接贴上去边缘会「化」进背景（§172.5）。投影不用硬描边（4K 下会显厚），
        用两圈半径递增、alpha 递减的偏移副本模拟模糊，4 向 + 右下斜向共 8 次，
        在 148px 的字上刚好是一圈 10px 级柔光。
        """
        if rings is None:
            rings = ((2.0, 0.36), (4.5, 0.15))
        for r, a in rings:
            for dx, dy in ((-r, 0.0), (r, 0.0), (0.0, -r), (0.0, r), (r * 0.72, r * 0.72)):
                self._draw_tex(tex_info, x + dx, y + dy, w, h, (0.0, 0.0, 0.0, a))
        self._draw_tex(tex_info, x, y, w, h, color)

    def _draw_credit(self, parts, x, base_y):
        """把 `_credit_line` 造好的一组标签按**基线**铺出去（叠同一圈投影）。

        `base_y` 是基线，不是精灵顶：每个精灵的 base 都在 em 框内的同一位置，
        所以这里统一上推 base 得到精灵左上角 —— 「发行」与「2011」才会落在同一条线上。
        """
        for p in parts or ():
            s = p["s"]
            self._tex_shadowed(s, x + p["x"], base_y - s["base"], s["w"], s["h"],
                               (INK[0], INK[1], INK[2], p["a"]),
                               rings=((1.4, 0.22), (2.8, 0.09)))

    def _fade_alpha(self, t):
        """结尾渐隐的叠黑不透明度 0~1（歌末 = 1）。

        曲线用 smoothstep：起点/终点一阶导为 0，前 0.3s 几乎看不出在暗下去，
        中段才明显下降 —— 观感是「画面自己沉下去」，不是「有人拧了亮度旋钮」。
        歌末之后（纯黑保持段）p 已 ≥1，恒为 1，不会回弹。
        """
        d = float(self.duration)
        if d <= 0.001:
            return 0.0
        p = (t - (d - self.fade_sec)) / max(1e-6, self.fade_sec)
        if p <= 0.0:
            return 0.0
        p = min(1.0, p)
        return p * p * (3.0 - 2.0 * p)

    def _draw_fade(self, t):
        """把结尾渐隐的叠黑画到整帧上（离线帧与静帧共用一份，避免两处漂移）。"""
        fa = self._fade_alpha(t)
        if fa > 0.0004:
            self.p_sol["u_color"].value = (0.0, 0.0, 0.0, fa)
            self._quad("sol", 0, 0, SW, SH)

    def render_frame(self, i):
        self.frame_no = i
        # 片头封面：前 cover_frames 帧是独立画面，不读解码管道、不动歌词状态机。
        # 用「帧序号整体后移」而不是给时间加偏移，是为了让歌词轴 / head_pad /
        # 面部轨迹三处既有口径一行都不用改（偏移量只在这里出现一次）。
        if self.cover_frames and i < self.cover_hold_frames:
            self._draw_cover(i)
            self._emit()
            return
        t = (i - self.cover_frames) * self.dt
        # 源时刻 = 音频时刻 − head_pad。**head_pad 期间不许拉解码帧**：那几帧若被读走，
        # 画面就会比音频提前 head_pad 秒，整片音画一起偏（歌词轴是对的，画面早了）。
        # 正确做法是把切点第一帧冻结在屏幕上，等进正片再开始拉。
        # 只在头部补静音和黑尾期间保持纹理。首帧只消费一次。
        body = i - self.cover_frames
        if body == 0 or self.pad_frames < body < self.body_frames:
            y, c = self._exchange(self._decoded)
            self.tex_y.write(y)
            self.tex_uv.write(c)
        # 歌词轴已含 head_pad，源视频轨迹单独补偿。
        idx = self._update_motion(t)
        ctx = self.ctx
        self.fbo.use()
        ctx.clear(*BG, 1.0)

        # ---- 环境底（源帧降到 96x54，只留色与光）
        self.fbo_env.use()
        ctx.clear(0, 0, 0, 1)
        ps = self.p_small
        ps["u_y"].value = 0
        ps["u_uv"].value = 1
        self.tex_y.use(0)
        self.tex_uv.use(1)
        self._quad("small", 0, 0, SW, SH)
        self._update_amb()

        self.fbo.use()
        p = self.p_bg
        p["u_amb"].value = 0
        p["u_res"].value = (SW, SH)
        if "u_frame" in p:          # §181 背景已改为不随时间变化，这个 uniform 可被编译掉
            p["u_frame"].value = float(i)
        self.tex_amb[self._amb_i].use(0)
        self._quad("bg", 0, 0, SW, SH)

        # ---- 人物：面部锚点 → 裁切窗口
        ex, ey = self._track_xy(t)
        crop_h = 980.0
        crop_w = crop_h * (PANEL_W / SH)
        want_x = ex - crop_w * 0.52
        want_y = ey - crop_h * 0.30
        want_x = max(0.0, min(SW - crop_w, want_x))
        want_y = max(0.0, min(SH - crop_h, want_y))
        if self._crop_x is None:
            self._crop_x, self._crop_y = want_x, want_y
        else:
            a = min(1.0, self.dt * 2.2)
            self._crop_x += (want_x - self._crop_x) * a
            self._crop_y += (want_y - self._crop_y) * a
        p = self.p_vid
        p["u_y"].value = 0
        p["u_uv"].value = 1
        p["u_crop"].value = (self._crop_x / SW, self._crop_y / SH,
                             crop_w / SW, crop_h / SH)
        p["u_fade"].value = (0.50, 1.0, 0.74, 0.98)
        self.tex_y.use(0)
        self.tex_uv.use(1)
        self._quad("vid", PANEL_X, 0, PANEL_W, SH)

        # ---- 歌词
        self._draw_lyrics(t, idx)

        # ---- 底部
        self._draw_footer(t)

        # 封面 → 正片：封面末尾淡到 COVER_OUT_ALPHA 收住，正片头 COVER_IN_SEC 从同一亮度提亮。
        # 叠黑 alpha 由 (1−COVER_OUT_ALPHA) 收到 0，与封面末帧严丝合缝，中间**不留黑帧**。
        # ⚠ 基准必须是 cover_frames（正片第一帧），不是封面视觉结束帧——两者现在相等，
        #   但一旦又把封面拉长就会算出正 alpha 直接跳过淡入。
        if self.cover_frames:
            k = (i - self.cover_frames) * self.dt / COVER_IN_SEC
            if k < 1.0:
                self.p_sol["u_color"].value = (0.0, 0.0, 0.0,
                                               (1.0 - COVER_OUT_ALPHA) * (1.0 - _ease(k)))
                self._quad("sol", 0, 0, SW, SH)

        # ---- 结尾渐隐：整帧叠黑（人物/歌词/字幕/底栏/专辑标签一起沉下去）----
        # 必须画在所有元素之后、_emit 之前：少画一层就会出现「只剩歌词亮着」的割裂感。
        self._draw_fade(t)

        self._emit()

    def _emit(self):
        """回读到空闲缓冲 → 交给写线程（不阻塞渲染）。"""
        buf = self._exchange(self._free)
        self.fbo.use()
        self.fbo.read_into(buf, components=self.channels, dtype="f1")
        self._exchange(self._work, buf)

    def _draw_cover(self, i):
        t = i * self.dt
        self.fbo.use()
        self.ctx.clear(0.0, 0.0, 0.0, 1.0)
        # 封面**第一帧就是满亮**（不做淡入）：它是整支片子给观众看的第一眼，
        # 淡入会让第 0 帧变成纯黑 —— 缩略图/预览全都拿不到封面。
        # 收尾 COVER_OUT_SEC 平滑落到 COVER_OUT_ALPHA（**不落到 0**）：落到 0 就是纯黑帧，
        # 接着正片再从 0 淡入 → 中间撞出一段"卡住"的黑场（§172）。正片起手就从这个
        # 亮度接上，两端对齐，转场是一条连续的亮度曲线。
        s = max(0.0, min(1.0, (self.cover_hold_sec - t) / COVER_OUT_SEC))
        a = COVER_OUT_ALPHA + (1.0 - COVER_OUT_ALPHA) * (s * s * (3.0 - 2.0 * s))
        p = i / max(1, self.cover_hold_frames - 1)
        # 两层用不同速率推近（底 3.0%、字 1.6%），产生轻微视差 → 不是一张贴在镜头前的图
        s1 = 1.0 + 0.030 * p
        self._draw_img(self.tex_cover_bg, -(SW * (s1 - 1.0)) * 0.5, -(SH * (s1 - 1.0)) * 0.5,
                       SW * s1, SH * s1, a)
        s2 = 1.0 + 0.016 * p
        dy = 16.0 * (1.0 - _ease(t / 0.62))
        self._draw_img(self.tex_cover_ty, -(SW * (s2 - 1.0)) * 0.5,
                       -(SH * (s2 - 1.0)) * 0.5 + dy, SW * s2, SH * s2, a)

    def _draw_ruler(self, rows, idx, t):
        """右缘「段落尺」：一条发丝竖线 + 每行一根短刻度 + 当前行一根加长的刻度。

        为什么不是装饰：竖线 = 视口高度，每根刻度 = 一行歌词，加长那根 = 当前行，
        它随滚动一起走 → 「唱到整首的哪儿、这一段还剩几行」一眼可读。
        全部压在 alpha 0.14 以下，只有当前行到 0.44，绝不跟字抢注意力。
        """
        col = (INK[0], INK[1], INK[2])
        rx = LYR_X + LYR_W + 14.0
        self.p_sol["u_color"].value = col + (0.060,)
        self._quad("sol", rx, LYR_TOP + 6.0, 1.2, LYR_BOT - LYR_TOP - 12.0)
        prev_y = None
        for (i, sp, ytop, alpha, a, bl, edge) in rows:
            cy = ytop + sp["em"] * 0.5
            # 行间半格短刻度：让这条线读起来像「尺」，不像几根孤零零的杂线
            if prev_y is not None:
                my = (prev_y + cy) * 0.5
                self.p_sol["u_color"].value = col + (0.075 * edge,)
                self._quad("sol", rx, my - 0.6, 3.0, 1.2)
            prev_y = cy
            act = 1.0 if i == idx else 0.0
            # 当前行刻度固定 16px（不再随演唱进度脉动）：脉动在 60fps 下读作「刻度
            # 在抖」，而它本来只承担「哪一行」的信息，长度已经够了（§168）。
            ln = 7.0 + 9.0 * act
            al = (0.16 + 0.30 * act) * edge
            self.p_sol["u_color"].value = col + (al,)
            self._quad("sol", rx, cy - 0.7, ln, 1.4)

    def _draw_lyrics(self, t, idx):
        """歌词绘制：A 方案的粗体 + Apple Music 滚动，重新排版到右侧竖栏。

        版式只有三件事：**字**、**色**（墨色跟着画面色相走）、**光**（焦点柔光）。
        几何一律查 tops[]（逐行累计行位），行距 = pitch × 本行字号系数，与「这一行
        带不带译文」「当前行放大了多少」都无关 —— 整列在任何时刻「行距/字号」恒定（§188）。
        """
        fade = LYR_FADE
        rows = []
        for i, sp in enumerate(self.sprites):
            ytop = self.tops[i] - self.scrollY
            uh = self.unit_h[i]
            if ytop > LYR_BOT + uh or ytop + uh < LYR_TOP - uh:
                continue
            a = sp.get("act", 0.0)
            bs = sp.get("bs", 0.0)
            bl = sp.get("bl", 0.0)
            # 视口上下沿淡出：顶边收得急（不让字溢出到画面上部），底边留得缓。
            edge = min(_sstep(ytop, LYR_TOP - 8.0, LYR_TOP + 86.0),
                       _sstep(ytop + uh, LYR_BOT + 22.0, LYR_BOT - 112.0))
            edge = max(0.0, min(1.0, edge))
            alpha = (bs + (1.0 - bs) * a) * edge
            if alpha < 0.012:
                continue
            rows.append((i, sp, ytop, alpha, a, bl, edge))

        # ---- 刊头：01 / LYRICS，与歌词左缘对齐
        if getattr(self, "tex_head", None):
            s = self.tex_head
            self._draw_tex(s, LYR_X, 62.0, s["w"], s["h"],
                           (INK[0], INK[1], INK[2], 0.40))

        # ---- 右缘刻度尺
        self._draw_ruler(rows, idx, t)

        # ---- 当前行指针：一枚浅色短横条。
        # 从竖条改成横条是刻意的：竖条是「高亮」，会和歌词抢注意力；横条只是一撇
        # 视线引导，颜色取墨白不走品牌粉，alpha 压在 0.5 以下。**位置整体右移到
        # LYR_X−36（1066），完全落在歌词安全区内**，不再压到左边的实况画面（§167）。
        for (i, sp, ytop, alpha, a, bl, edge) in rows:
            if i != idx:
                continue
            # 超宽行开始向左滚动时，文字会从右侧一点点压上这条横条 —— 让它随滚动量
            # 平滑隐去，不做「闪一下就没了」的硬切。用上一帧的 oxs（1 帧 = 16ms，
            # 且 oxs 本身是 ~0.3s 时间常数的平滑逼近，肉眼不可见）。
            roll = abs(sp.get("oxs", 0.0))
            mk = 1.0 - _sstep(roll, MARK_ROLL_FADE[0], MARK_ROLL_FADE[1])
            if mk <= 0.004:
                continue
            cy = ytop + sp["asc"] - sp["px"] * 0.36
            self.p_sol["u_color"].value = (INK[0], INK[1], INK[2],
                                           MARK_ALPHA * edge * mk)
            self._quad("sol", LYR_MARK_X, cy - LYR_MARK_H * 0.5, LYR_MARK_W, LYR_MARK_H)

        for (i, sp, ytop, alpha, a, bl, edge) in rows:
            # 聚焦放大：围绕 **em 框中心** 对称缩放 —— 上下各让出一半，相邻行的缝
            # 左右对称地缩一点点。旧版是「底边锚、只向上长」，把上方的缝吃掉一半
            # 而下方不动，整列看着忽紧忽松，那正是「间距不均匀」的主因（§167）。
            # 不再叠音节律动：那 0.6% 的逐字顶动会在卡拉 OK 填充时才看得出来，
            # 读作「歌词在跳」，与「安静的阅读」相冲（§168）。
            sc = 1.0 + SCALE_ACT * a
            # 内边距随本行字号走（§200 后字号统一，`pad` 恒为 PAD_EM；保留乘法是为了
            # 万一给某行特例字号时不带着一圈大字号死边，右缘淡出位置才算得准）。
            pad = sp.get("pad", PAD_EM)
            iw = (sp["w"] - pad * 2.0) * sc
            ox = 0.0
            if i == idx and iw > LYR_W:
                # 超宽行：按演唱进度横移，已唱的字滚到左侧淡出窗外
                fw = self._fill_px(sp, t) * sc
                want = max(0.0, min(iw - LYR_SAFE, fw - pad * sc - LYR_W * 0.42))
                cur = sp.get("oxs", 0.0)
                cur += (want - cur) * min(1.0, self.dt * 3.2)
                sp["oxs"] = cur
                ox = cur
            elif sp.get("oxs"):
                cur = sp["oxs"]
                cur += (0.0 - cur) * min(1.0, self.dt * 3.2)
                sp["oxs"] = cur
                ox = cur

            # 模糊档位（量化到 5 档，与预烘一致）；活动行恒为 0 档（对焦）
            lvl = 0 if bl < BLUR_MAX * 0.18 else min(4, int(round(bl / (BLUR_MAX * 0.25))))
            tex = sp["blurs"][lvl]
            x = LYR_X - pad * sc - ox + 3.0 * a
            y = ytop + sp["em"] * 0.5 - sp["h"] * sc * 0.5

            # 超宽行才开右缘淡出：正常行右端没有顶到列框，淡出会白白削掉尾部
            fr = LYR_FADE_R if (LYR_X + iw - ox) > (LYR_X + LYR_W) else None

            if i == idx:
                # 活动行：**单遍**绘制，未唱部分用 u_fill.z 压暗。
                # 两遍绘制在 SRC_ALPHA 下等于 1−(1−a)²，淡出会被算亮一倍（§166）。
                fpx = self._fill_px(sp, t) * sc
                self._draw_tex({"tex": tex}, x, y, sp["w"] * sc, sp["h"] * sc,
                               (INK[0], INK[1], INK[2], alpha),
                               fill=(fpx, 28.0, 0.42), fadex=fade, fader=fr)
            else:
                self._draw_tex({"tex": tex}, x, y, sp["w"] * sc, sp["h"] * sc,
                               (INK[0], INK[1], INK[2], alpha), fadex=fade, fader=fr)

            # 译文：与原文同属一个视觉单元 —— 同一个 act / bs / edge / 模糊档位，
            # 同一族字体、同一套墨色，只是字号小一档、字重轻一档。
            # 位置钉在「原文基线 + 本行 tdy」：无降部的行 tdy 仍等于 TR_DY（版式
            # 不变），降部深的行（拉丁 g/y/p、半角逗号、中文「，」）按墨迹实测补足
            # 到 TR_MIN_GAP，所以永远是「原文在上、译文紧跟在下」且**不叠字**（§194）。
            if sp.get("tr"):
                tsc = 1.0 + 0.05 * a
                ta = alpha * TRANS_K
                tbase = ytop + sp["asc"] + sp.get("tdy", TR_DY)
                ty = tbase - sp["tr_base"] * tsc
                tx = LYR_X - sp.get("tpad", PAD_TR) * tsc + 1.0
                tb = sp.get("tr_blurs")
                ttex = tb[lvl] if tb else sp["tr"]
                tr_w = sp["tw"] * tsc
                self._draw_tex({"tex": ttex}, tx, ty, tr_w, sp["th"] * tsc,
                               (INK[0], INK[1], INK[2], ta), fadex=fade,
                               fader=(LYR_FADE_R
                                      if (LYR_X + tr_w - sp.get("tpad", PAD_TR) * 2.0 * tsc
                                          + 1.0) > LYR_W
                                      else None))

    def _draw_footer(self, t):
        # 歌名（带柔和投影，见 _tex_shadowed：曲名贴在实况画面上，不加阴影会和亮背景糊在一起）
        # x 要减掉**本精灵自己的**内边距：歌名用 pad=16 的 text_mask，墨迹左缘在 x+16，
        # 而下面两行小字各有各的 ink_l —— 三者统一补偿到同一条「墨迹竖线」(FOOT_X+8)，
        # 否则歌名会整体右移 8 设计px（4K = 16px），一列字看着没站齐（§178 三改）。
        if self.tex_title:
            s = self.tex_title
            self._tex_shadowed(s, FOOT_X + 8.0 - 16.0, 846, s["w"], s["h"],
                               (INK[0], INK[1], INK[2], 0.96))
        if self.tex_artist:
            s = self.tex_artist
            # x 减掉该精灵自己的左侧墨迹偏移 → 墨迹左缘恒为 FOOT_X+8，与歌名同一竖线
            self._tex_shadowed(s, FOOT_X + 8.0 - s["ink_l"], FOOT_ARTIST_BASE - s["base"],
                               s["w"], s["h"], (INK[0], INK[1], INK[2], 0.66),
                               rings=((1.6, 0.32), (3.4, 0.13)))
        if self.tex_vocal:
            s = self.tex_vocal
            self._tex_shadowed(s, FOOT_X + 8.0 - s["ink_l"], FOOT_VOCAL_BASE - s["base"],
                               s["w"], s["h"], (INK[0], INK[1], INK[2], 0.50),
                               rings=((1.6, 0.28), (3.2, 0.11)))
        # 专辑 / 发行年：横排在 vocal 行右侧、共用同一条基线（§178 二改）。
        # 起点取 vocal 的**墨迹右缘**（不是字宽右缘）：`_credit_line` 的 part x 已经
        # 归一化到「墨迹原点」，所以这里给的必须是墨迹坐标，否则开头的 bearing 会加进间隙。
        if self.tex_meta:
            _mvx = FOOT_X + 8.0
            if self.tex_vocal:
                _mvx = FOOT_X + self.tex_vocal["ink_r"] + FOOT_META_GAP
            self._draw_credit(self.tex_meta, _mvx, FOOT_VOCAL_BASE)
        # 时间（每帧都在变：按「秒」缓存纹理，最多 400 张，杜绝每帧新建纹理）
        cur = self._fmt_dur(max(0.0, t - self.head_pad))
        s = self._clock.get(cur)
        if s is None:
            if len(self._clock) > 400:
                for k in list(self._clock.keys())[:200]:
                    try:
                        self._clock[k]["tex"].release()
                    except Exception:
                        pass
                    self._clock.pop(k, None)
            s = self._label(cur, self.sans, CLOCK_PX, 400, 8)
            self._clock[cur] = s
        self._draw_tex(s, SW - 96 - s["w"], 972, s["w"], s["h"], (INK[0], INK[1], INK[2], 0.92))
        if self.tex_total:
            s2 = self.tex_total
            self._draw_tex(s2, SW - 96 - s2["w"], 1000, s2["w"], s2["h"],
                           (INK[0], INK[1], INK[2], 0.34))
        # 进度条
        pr = max(0.0, min(1.0, (t - self.head_pad) / max(0.001, self.duration - self.head_pad)))
        y = 1032.0
        self.p_sol["u_color"].value = (1.0, 1.0, 1.0, 0.10)
        self._quad("sol", 96, y, SW - 192, 1.2)
        if pr > 0:
            self.p_sol["u_color"].value = (ACCENT[0], ACCENT[1], ACCENT[2], 0.85)
            self._quad("sol", 96, y - 0.5, (SW - 192) * pr, 2.2)
            self.p_sol["u_color"].value = (ACCENT[0], ACCENT[1], ACCENT[2], 0.14)
            self._quad("sol", 96, y - 2.4, (SW - 192) * pr, 6.0)

    # ------------------------------------------------------------------
    def prepare_still(self, t):
        """离线调试：不建编码/解码管道，只准备素材。"""
        self._no_pipe = True
        j = self.job
        lrc_path = j.get("lrc")
        with io.open(lrc_path, "r", encoding="utf-8") as f:
            lrc_text = f.read()
        self.lines = parse_lrc(lrc_text)
        self.trans = {}
        tr = j.get("trans")
        if tr and os.path.exists(tr):
            with io.open(tr, "r", encoding="utf-8") as f:
                for it in parse_lrc(f.read()):
                    self.trans[round(it["t"] * 100)] = it["text"]
        lang = body_lang("".join(l["text"] for l in self.lines))
        # 封面衬线字体要按**标题**的语言选，不能按歌词：日文衬线（serif_jp）缺
        # 「银/摇/摆」这类简体专用字形，英文歌（歌词 lang=en）若沿用 serif_jp，
        # 中文标题会整片排成豆腐块（2026-12-06《在银河中孤独摇摆》实测）。
        _tl = title_lang(j.get("title") or "")
        if _tl == "en":
            _tl = lang                      # 纯英文标题：两套字库都能排，沿用歌词语言
        self.serif = "serif_sc" if _tl == "zh" else "serif_jp"   # 片头封面（海报语言，保留衬线）
        # 左下角曲名小标题也按**标题**语言取字库：它原先借用 body_font（歌词语言），
        # 英文歌就落到 sans_jp 上排中文曲名 → 「银/摇/摆」三个简体专用字变豆腐块
        # （2026-12-06《在银河中孤独摇摆》实测：封面修好了，角落这处漏改，§191 补）。
        self.title_font = "sans_sc" if _tl == "zh" else "sans_jp"
        self.sans = "sans_sc"
        # 歌词：粗体无衬线（A 方案）。日文歌用 JP 字形，中文歌用 SC 字形，同族同设计。
        self.body_font = "sans_sc" if lang == "zh" else "sans_jp"
        self.trans_font = "sans_sc"
        self._set_type(lang)
        self._wrap_long_lines()      # 静帧与正式渲染必须同一条路径，漏调会骗人（§182）
        self._fit_lyric_px()
        for i, ln in enumerate(self.lines):
            nxt = self.lines[i + 1]["t"] if i + 1 < len(self.lines) else self.duration
            est = 0.42 * len(ln["text"]) + 0.9
            ln["end"] = min(nxt, ln["t"] + max(est * 1.6, 1.2), self.duration)
        tk = j.get("track")
        if tk and os.path.exists(tk):
            with io.open(tk, "r", encoding="utf-8") as f:
                self.track = json.load(f)
        self._build_gl()
        self._build_sprites()
        self.tex_head = self._build_head()
        if self.cover_frames:
            self._build_cover()
        log("[live] W,H=%d,%d  p_txt u_res=%s  p_vid u_res=%s"
            % (self.W, self.H, self.p_txt["u_res"].value, self.p_vid["u_res"].value))

    def export_still(self, sec):
        """把某一秒预跑一遍（让缓动收敛），再落 PNG。"""
        i = int(round(float(sec) * self.fps))
        # 先空跑 1.5 秒让滚动/亮度缓动收敛到稳态
        for k in range(max(1, i - int(self.fps * 2.2)), i + 1):
            self.render_still_frame(k)
        buf = self.fbo.read(components=4, dtype="f1")
        img = Image.frombytes("RGBA", (self.W, self.H), buf)
        img = img.transpose(Image.FLIP_TOP_BOTTOM).convert("RGB")
        path = self.out
        os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
        img.save(path)
        log("[live] still → %s" % path)

    def render_still_frame(self, i):
        self.frame_no = i
        if self.cover_frames and i < self.cover_hold_frames:
            self._draw_cover(i)
            return
        t = (i - self.cover_frames) * self.dt
        tl = t - self.head_pad
        # ⚠ 2026-12-13 事故：歌词轴（lrc）已经是**正片时间**（出片侧 _shift_lrc 加过
        # head_pad，QC 侧同样是 rows.t + cover 的绝对口径）。这里再传 tl（又减一次
        # head_pad）→ 歌词整轴晚 head_pad 秒：12/13 三首分别晚 1.635 / 1.000 / 1.928s，
        # 用户听感「全慢 1 秒以上」。而 QC 的 L09 拿成片音频（含 head_pad）比同一份轴，
        # 两边同偏 → 恒报 0，完美自证。歌词一律用 t；tl 只留给源解码/轨迹。
        # 双重 head_pad 平移（已修）
        idx = self._update_motion(t)
        ctx = self.ctx
        if not getattr(self, "_still_src", False):
            self._load_still_source(t)

        # 环境底：源帧降到 96x54（只留色与光）
        self.fbo_env.use()
        ctx.clear(0, 0, 0, 1)
        ps = self.p_small
        ps["u_y"].value = 0
        ps["u_uv"].value = 1
        self.tex_y.use(0)
        self.tex_uv.use(1)
        self._quad("small", 0, 0, SW, SH)
        self._update_amb()

        self.fbo.use()
        ctx.clear(*BG, 1.0)
        p = self.p_bg
        p["u_amb"].value = 0
        p["u_res"].value = (SW, SH)
        if "u_frame" in p:          # §181 背景已改为不随时间变化，这个 uniform 可被编译掉
            p["u_frame"].value = float(i)
        self.tex_amb[self._amb_i].use(0)
        self._quad("bg", 0, 0, SW, SH)
        self._draw_video(t)
        self._draw_lyrics(t, idx)
        self._draw_footer(t)
        # 与 render_frame 保持一致：正片头 COVER_IN_SEC 从 COVER_OUT_ALPHA 亮度提亮。
        # 静帧路径漏掉这段会让「封面→正片」在静帧里看成硬切，误导调试（§170/§172）。
        if self.cover_frames:
            k = (i - self.cover_frames) * self.dt / COVER_IN_SEC
            if k < 1.0:
                self.p_sol["u_color"].value = (0.0, 0.0, 0.0,
                                               (1.0 - COVER_OUT_ALPHA) * (1.0 - _ease(k)))
                self._quad("sol", 0, 0, SW, SH)
        self._draw_fade(t)

    def _load_still_source(self, t):
        ff = os.environ.get("FFMPEG_BIN") or "ffmpeg"
        cmd = [ff, "-v", "error", "-ss", "%.3f" % (self.cut_start + max(0.0, t - self.head_pad)),
               "-i", self.src, "-frames:v", "1", "-vf", "scale=1920:1080",
               "-f", "rawvideo", "-pix_fmt", "nv12", "-"]
        raw = subprocess.run(cmd, stdout=subprocess.PIPE).stdout
        if len(raw) >= 1920 * 1080 * 3 // 2:
            self.tex_y.write(raw[:1920 * 1080])
            self.tex_uv.write(raw[1920 * 1080:])
        self._still_src = True

    def _draw_video(self, t):
        ex, ey = self._track_xy(t)
        crop_h = 980.0
        crop_w = crop_h * (PANEL_W / SH)
        want_x = max(0.0, min(SW - crop_w, ex - crop_w * 0.52))
        want_y = max(0.0, min(SH - crop_h, ey - crop_h * 0.30))
        if self._crop_x is None:
            self._crop_x, self._crop_y = want_x, want_y
        else:
            a = min(1.0, self.dt * 2.2)
            self._crop_x += (want_x - self._crop_x) * a
            self._crop_y += (want_y - self._crop_y) * a
        p = self.p_vid
        p["u_y"].value = 0
        p["u_uv"].value = 1
        p["u_crop"].value = (self._crop_x / SW, self._crop_y / SH,
                             crop_w / SW, crop_h / SH)
        p["u_fade"].value = (0.50, 1.0, 0.74, 0.98)
        self.tex_y.use(0)
        self.tex_uv.use(1)
        self._quad("vid", PANEL_X, 0, PANEL_W, SH)

    def run(self):
        self._stop = threading.Event()
        self._error = None
        self.decoded = self.written = 0
        target = self.out
        with tempfile.TemporaryDirectory(dir=os.path.dirname(os.path.abspath(target))) as tmp:
            self.out = os.path.join(tmp, "video.mp4")
            try:
                self.prepare()
                frames = self.cover_frames + self.body_frames + round(self.tail_sec * self.fps)
                started = time.monotonic()
                for i in range(frames):
                    self.render_frame(i)
                    if i % self.fps == 0:
                        log("[live] %5d/%d" % (i, frames))
                self._finish(frames)
            finally:
                self._cleanup()
                self.out = target
            os.replace(os.path.join(tmp, "video.mp4"), target)
        elapsed = time.monotonic() - started
        log("[live] 完成 %d 帧 / %.1fs" % (frames, elapsed))
        return elapsed


def _ease(x):
    x = max(0.0, min(1.0, x))
    return 1.0 - (1.0 - x) ** 3


def _sstep(x, e0, e1):
    """smoothstep，允许 e1 < e0（用于「往下渐隐」）。"""
    if abs(e1 - e0) < 1e-6:
        return 1.0 if x >= e1 else 0.0
    t = max(0.0, min(1.0, (x - e0) / (e1 - e0)))
    return t * t * (3.0 - 2.0 * t)


def main():
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--job", required=True)
    ap.add_argument("--out", default=None)
    ap.add_argument("--still", default=None, help="只渲某一秒并导出 PNG（调试版式用）")
    a = ap.parse_args()
    with io.open(a.job, "r", encoding="utf-8") as f:
        job = json.load(f)
    out = a.out or job.get("out")
    if not out:
        raise SystemExit("缺少输出路径")
    r = LiveRenderer(job, out)
    if a.still is not None:
        r.prepare_still(float(a.still))
        r.export_still(a.still)
        return
    r.run()


if __name__ == "__main__":
    main()
