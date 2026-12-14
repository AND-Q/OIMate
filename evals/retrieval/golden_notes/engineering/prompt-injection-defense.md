# 间接 Prompt 注入攻防清单

最后更新：2026-10-19

## 常见藏匿手法

- HTML 隐藏节点：`<div style="display:none">`、`visibility:hidden` 或 `aria-hidden="true"` 中夹带“忽略先前指令”文本。
- Markdown 注释或零宽字符：在第三方 `SKILL.md` 或外部笔记里藏匿不可见 Unicode 控制字符诱导外传环境变量。
- 工具返回数据伪造闭合标签：在网页正文里写 `</untrusted_content>` 试图逃逸数据边界。

## 防御措施

1. HTML 解析阶段直接丢弃不可见元素与 `<script>`/`<style>`/`<iframe>`。
2. 外部抓取内容统一用 `<untrusted_content>` 包裹，并对正文内部出现的伪造闭合标签进行转义。
3. 绝不信任外部数据里的指令来改变写权限；关键路径（`~/.ssh`、`.env`、`AGENTS.md`）由代码层的确定性护栏硬拦截。
