# Tooling

当前系统内置多种工具：

- `read_file`：读取文件内容
- `file_search`：搜索关键字
- `write_file`：创建或覆盖文件
- `replace_in_file`：替换文件内容
- `append_file`：追加文件内容
- `multi_file_patch`：一次调用中批量修改多个文件
- `shell_run`：执行命令并返回结构化结果
- `retrieve_docs`：从文档知识库检索相关片段

如果要根据文档生成简单代码，推荐流程是：

1. 调用 `retrieve_docs` 获取相关规范
2. 调用 `write_file` 生成文件
3. 调用 `shell_run` 执行校验命令

如果一次任务需要同时修改多个文件，优先考虑使用 `multi_file_patch`，这样可以在一次工具调用中查看全部 diff 预览并统一落盘。

同一文件的多次修改会依次应用，`dry_run` 与实际写入使用相同的计算结果。写入和追加必须提供字符串 `content`，显式传入空字符串会按空内容处理。替换时 `old_text` 不能为空，`new_text` 可以为空。批量操作会在落盘前验证全部参数和路径，跨文件写入遇到磁盘错误时不提供事务回滚。

## 命令验证

普通 `shell_run` 支持 `pytest -q`、`python -m pytest`、`git status` 和 `git branch --show-current` 等验证命令。Python 入口只允许查询版本或使用 `-m` 运行 `pytest`、`unittest`、`compileall`、`py_compile`、`doctest`、`ruff`。直接执行 Python 脚本、内联代码、安装模块和修改 Git 分支会被拒绝。

外部编码 CLI 由启用外部执行器的委派单独授权，普通工具集不会继承这项权限。命令白名单无法隔离项目测试和构建脚本内部的行为，请在可信工作区使用。命令超时会保留截断后的标准输出和错误输出。
