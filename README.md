# API Inventory

[English](#english) · [简体中文](#简体中文)

## English

API Inventory extracts server-side HTTP routes from local Java and Go projects. It accepts a source directory or ZIP archive and scans offline without building or launching the application.

### Installation and usage

Use Python 3.11 or later. Installation uses the pinned dependencies in `pyproject.toml`. For offline installation, prepare a local wheel directory ahead of time.

```sh
python -m pip install .
api-inventory scan ./source --out ./scan-result
api-inventory scan ./source.zip --out ./scan-result --jobs 4 --zip-encoding gbk
api-inventory scan ./source --out ./scan-result --profile staging,prod --config services.json
```

If you run `inventory.py` directly, install the project with the same interpreter. On Windows, run `.venv\Scripts\python.exe -m pip install .` from the project directory before scanning with that virtual environment. If a parser dependency cannot be loaded, the command exits before scanning and prints installation instructions to standard error.

#### Run interactively in PyCharm

Select the Python interpreter with the project dependencies installed, then run `inventory.py` without script arguments. Enter the source directory or ZIP path in the Run console. At the output prompt, enter a directory or press Enter to use `scan-results/<source-name>` under the run configuration's working directory. The console shows the output location, fatal errors, and diagnostics for partial scans.

`--jobs` defaults to the smaller of 8 and the number of CPU cores, reusing up to that many isolated parser workers with per-file timeouts and automatic crash recovery. Each scan publishes a new CSV and JSON pair, preserves earlier results, and prints the two paths. In CI, check the exit code and use the matching report for the current run before consuming its CSV.

### Service and contract mappings

See `services.example.json`. Use input-relative paths and write `"."` for the root service. The longest matching directory mapping takes precedence, followed by the Spring application name and then the module directory name.

| Contract mode | Path resolution |
|---|---|
| `service` | Use Swagger `basePath` or the effective OpenAPI `servers` path. Set `service_prefix` to override it. |
| `relative` | Prepend the explicit `service_prefix` or the effective Spring Boot service prefix. |
| `public` | Replace `public_prefix` with `service_prefix` at a complete path-segment boundary. |

Use `specs` to bind a shared contract to a `service_name`. The `exclude_specs` list accepts input-relative file and directory paths.

### Output

Each scan produces `<repository>_<local timestamp>.csv` and `<repository>_<local timestamp>.json`, for example `spring-petclinic_20261201T010203.csv`. If the name is already in use for that second, both files receive the next numeric suffix (`_2`, `_3`, and so on). The repository name comes from the input directory basename or the ZIP filename without its extension. CSV rows are sorted by service name, URI, and HTTP method.

```csv
method,uri,service_name,file_name
GET,/api/orders/{id},order-service,OrderController.java
```

`file_name` is the basename of the declaration file. It prefers source code when a route is also present in a contract. For contract-only routes, it identifies the contract file or the file containing the referenced Path Item. The JSON report includes the same field alongside full evidence paths.

The JSON report contains the scan status, file count, route count, active profiles, elapsed time, diagnostics, and evidence for each route. The `classification` field is `source_only`, `spec_only`, or `both`. The inventory describes declarations in source files and local contracts. Check deployment policies separately to determine public exposure.

| Exit code | Result |
|---|---|
| 0 | Scan completed and both output files were published. |
| 1 | A dependency, input validation, configuration, or publication failed. Details are written to standard error. |
| 2 | Scan partially completed. The output contains confirmed routes and diagnostics that require review. |

### Verification and coverage

```sh
python -m unittest -v
```

The tests generate local fixtures for acceptance cases AT01–AT18 along with regression cases. Coverage includes Spring MVC inheritance and method conditions, Java enums/anonymous classes/static imports, Spring Boot profile precedence, Gin route groups, legacy and modern Go ServeMux patterns, local contract references, ZIP limits, persistent worker pool reuse and crash recovery, and deterministic output with concurrent workers.

All 29 tests passed on Windows with Python 3.11. The AT18 fixture scans three files and verifies byte-for-byte equality between runs with `--jobs 1` and `--jobs 4` after removing the duration field. In a 100-file mixed Java/Go/YAML benchmark with 4 workers, the persistent parser pool reduced parse time from 5.99 s to 0.29 s (~20.5x speedup) with identical output.

The acceptance suite uses static fixtures. Runtime comparison against Spring MVC and Spring Boot remains unverified. The analyzer uses a conservative static model for local Spring configuration and route declarations. Its current evaluation scope excludes Java constants defined in other files, complex generic inheritance, composed annotations, programmatic registration, and Go routes built across function boundaries. External configuration and routes that cannot be resolved statically require review.

## 简体中文

从本地 Java 和 Go 项目提取服务端 HTTP 路由。支持源码目录和 ZIP，扫描时离线运行，无需编译项目或启动服务。

### 安装与运行

使用 Python 3.11 或更新版本。安装时会解析 `pyproject.toml` 中锁定版本的依赖。离线安装可使用预先准备好的 wheel 目录。

```sh
python -m pip install .
api-inventory scan ./source --out ./scan-result
api-inventory scan ./source.zip --out ./scan-result --jobs 4 --zip-encoding gbk
api-inventory scan ./source --out ./scan-result --profile staging,prod --config services.json
```

如果直接运行 `inventory.py`，请用同一个 Python 解释器安装项目。在 Windows 上使用 `.venv` 时，先在项目目录执行 `.venv\Scripts\python.exe -m pip install .`。若解析依赖无法加载，命令会在扫描前退出，并把安装提示写到标准错误。

#### 在 PyCharm 控制台交互扫描

选择已安装项目依赖的 Python 解释器，直接运行 `inventory.py`，运行配置中的脚本参数留空。在 Run 控制台输入源码目录或 ZIP 路径，再输入输出目录。输出目录直接按 Enter 时，结果保存到运行配置工作目录下的 `scan-results/<源码名称>`。控制台会显示结果位置、导致扫描中止的错误，以及部分完成时的诊断。

`--jobs` 默认为 CPU 核心数与 8 中较小的值，并在单次扫描中按需复用对应数量的隔离常驻解析进程（保留单文件超时与崩溃自动恢复）。每次扫描都会生成一对新的 CSV 和 JSON 文件，并在控制台显示路径。之前的文件会保留。CI 可结合退出码和本次扫描对应的报告读取 CSV。

### 服务与契约映射

参考 `services.example.json`。目录和文件使用输入根相对路径。根服务写作 `"."`。最长目录映射优先，随后尝试 Spring 应用名，再使用模块目录名。

| 契约模式 | 路径处理 |
|---|---|
| `service` | 使用 Swagger `basePath` 或 OpenAPI 生效的 `servers` 路径，可用 `service_prefix` 显式覆盖 |
| `relative` | 拼接显式 `service_prefix` 或 Spring Boot 服务前缀 |
| `public` | 按完整路径段把 `public_prefix` 改写为 `service_prefix` |

`specs` 可以把共享契约绑定到指定的 `service_name`。`exclude_specs` 接受输入根相对文件或目录。

### 输出

每次扫描生成 `<仓库名>_<系统本地时间戳>.csv` 和 `<仓库名>_<系统本地时间戳>.json`，例如 `spring-petclinic_20261201T010203.csv`。同一秒内重名时，两份文件共用递增后缀 `_2`、`_3` 等。仓库名取源码目录名或去掉扩展名的 ZIP 文件名。CSV 按服务名、URI、方法排序，示例：

```csv
method,uri,service_name,file_name
GET,/api/orders/{id},order-service,OrderController.java
```

`file_name` 是接口声明的文件名。同一路由有源码和契约记录时优先取源码文件名。仅有契约记录时，取契约文件名或被引用的 Path Item 所在文件名。JSON 报告也包含此字段，并保留完整的相对路径作为证据。

JSON 报告提供扫描状态、文件数、接口数、活动 profile、耗时、诊断和逐路由证据。`classification` 为 `source_only`、`spec_only` 或 `both`。路由代表源码或本地契约中的声明，公网暴露需结合部署侧策略核实。

| 退出码 | 结果 |
|---|---|
| 0 | 完成，写出两份文件 |
| 1 | 依赖、输入、配置或发布失败，错误写入标准错误 |
| 2 | 部分完成，写出已确认路由及待复核诊断 |

### 验收及覆盖范围

```sh
python -m unittest -v
```

测试样本由测试创建，覆盖需求 AT01–AT18 及回归用例，包括 Spring MVC 继承和方法条件、Java 枚举/匿名类/静态导入、Spring Boot profile 覆盖、Gin 分组、Go ServeMux 新旧模式、本地契约引用、ZIP 限额、常驻解析进程池复用与崩溃恢复以及并发输出一致性。

Windows、Python 3.11 下共运行 29 项测试，全部通过。AT18 扫描固定的 3 个测试文件，并验证 `--jobs 1` 与 `--jobs 4` 的输出字节一致（耗时字段除外）。在 100 个混合 Java/Go/YAML 文件的 4 并发基准测试中，常驻解析进程池将解析耗时从 5.99 s 降至 0.29 s（约 20.5 倍加速），且输出完全一致。

当前验收使用本地静态测试样本。Spring MVC / Spring Boot 的实际运行时差分对照尚未执行。源码分析采用静态近似，Java 跨文件常量、复杂泛型继承、组合注解和程序式注册，以及 Go 跨函数构建的路由不在当前求值范围。Spring 配置仅覆盖可静态解析的本地配置子集。外部配置和无法确定的路由需要人工复核。
