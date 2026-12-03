#!/usr/bin/env python3
"""
打包 upsmon-nut-native v3.0.1 FPK
PDSD 普迪斯盾 UPS 直连版（不依赖 NUT 驱动）

app.tgz 根层结构（fnOS 约定）：
    app/   → 程序文件（www/ups_web.py）
    ui/    → 桌面入口（config + images），必须与 app/ 同级
"""
import os, tarfile, gzip, io

ROOT = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(ROOT, "native-template", "upsmon-native")


def read_version():
    """从 manifest 读取版本号"""
    with open(os.path.join(SRC, "manifest"), "r", encoding="utf-8") as f:
        for line in f:
            if line.strip().startswith("version"):
                return line.split("=", 1)[1].strip()
    return "0.0.0"


VERSION = read_version()
OUT = os.path.join(ROOT, f"upsmon-nut-native-{VERSION}.fpk")
APPTGZ_NAME = "app.tgz"

# app.tgz 内需要包含的目录（都放在根层）
INNER_DIRS = ["app", "ui"]


def make_tar_gz(dirs):
    """把多个目录打成 tar.gz，每个目录保留自身名字作为顶层目录"""
    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode='wb') as gz:
        with tarfile.open(fileobj=gz, mode='w') as tar:
            for d in dirs:
                src_dir = os.path.join(SRC, d)
                for root, subdirs, files in os.walk(src_dir):
                    for name in subdirs:
                        full = os.path.join(root, name)
                        arc = os.path.relpath(full, SRC).replace('\\', '/')
                        info = tarfile.TarInfo(arc)
                        info.type = tarfile.DIRTYPE
                        info.mode = 0o755
                        tar.addfile(info)
                    for name in files:
                        full = os.path.join(root, name)
                        arc = os.path.relpath(full, SRC).replace('\\', '/')
                        with open(full, 'rb') as f:
                            data = f.read()
                        info = tarfile.TarInfo(arc)
                        info.size = len(data)
                        info.mode = 0o755 if arc.endswith('.py') else 0o644
                        info.uid = 0
                        info.gid = 0
                        tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()

def make_file_tar(file_path, arcname):
    """把单个文件打成 tar 条目（用于 app.tgz 占位符/嵌入包）"""
    with open(file_path, 'rb') as f:
        data = f.read()
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode='w') as tar:
        info = tarfile.TarInfo(arcname)
        info.size = len(data)
        info.mode = 0o644
        info.uid = 0
        info.gid = 0
        tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()

print(f"源目录: {SRC}")
print(f"输出: {OUT}")

# 1. 生成 app.tgz (内嵌 app/ + ui/，两者同级放在根层)
print("\n1. 生成 app.tgz ...")
app_tgz_data = make_tar_gz(INNER_DIRS)
print(f"   app.tgz 大小: {len(app_tgz_data)} bytes")

# 2. 收集所有外层文件
print("\n2. 收集外层文件 ...")

outer_files = []

# app.tgz (内嵌)
outer_files.append(("app.tgz", app_tgz_data, 0o644))

# 其他所有文件（manifest, cmd/*, config/*, ICON*, wizard/*）
for entry in os.listdir(SRC):
    full = os.path.join(SRC, entry)
    if entry in INNER_DIRS or entry == "app.tgz":
        continue
    
    if os.path.isdir(full):
        for root, dirs, files in os.walk(full):
            for name in files:
                fp = os.path.join(root, name)
                arc = os.path.relpath(fp, SRC).replace('\\', '/')
                with open(fp, 'rb') as f:
                    data = f.read()
                
                mode = 0o644
                if arc.startswith('cmd/'):
                    mode = 0o755
                elif arc.endswith('.png'):
                    mode = 0o644
                
                outer_files.append((arc, data, mode))
    elif os.path.isfile(full):
        with open(full, 'rb') as f:
            data = f.read()
        mode = 0o644
        outer_files.append((entry, data, mode))

print(f"   外层文件数: {len(outer_files)}")
for name, _, _ in outer_files:
    print(f"     - {name}")

# 3. 拼成外层 tar (POSIX USTAR 格式)
print("\n3. 生成外层 tar ...")
tar_buf = io.BytesIO()
with tarfile.open(fileobj=tar_buf, mode='w', format=tarfile.USTAR_FORMAT) as tar:
    for name, data, mode in outer_files:
        info = tarfile.TarInfo(name)
        info.size = len(data)
        info.mode = mode
        info.uid = 0
        info.gid = 0
        info.uname = ""
        info.gname = ""
        tar.addfile(info, io.BytesIO(data))

tar_data = tar_buf.getvalue()
print(f"   tar 大小: {len(tar_data)} bytes")

# 4. gzip 压缩成 .fpk
print("\n4. gzip 压缩成 .fpk ...")
with gzip.open(OUT, 'wb', compresslevel=9) as gz:
    gz.write(tar_data)

size_kb = os.path.getsize(OUT) / 1024
print(f"\n✅ 完成! {OUT} ({size_kb:.1f} KB)")

# 5. 验证
print("\n5. 验证 ...")
with gzip.open(OUT, 'rb') as gz:
    with tarfile.open(fileobj=gz, mode='r') as tar:
        members = tar.getnames()
        print(f"   外层条目: {len(members)}")
        for m in members:
            print(f"     {m}")
        assert "app.tgz" in members, "缺少 app.tgz!"
        assert "manifest" in members, "缺少 manifest!"
        
        # 验证 app.tgz 能被解压
        tgz_member = tar.getmember("app.tgz")
        tgz_data = tar.extractfile(tgz_member).read()
        with gzip.GzipFile(fileobj=io.BytesIO(tgz_data)) as inner_gz:
            with tarfile.open(fileobj=inner_gz, mode='r') as inner_tar:
                inner_members = inner_tar.getnames()
                print(f"   app.tgz 内部: {len(inner_members)}")
                for m in inner_members[:10]:
                    print(f"     {m}")
        
        print("\n✅✅✅ FPK 结构验证通过！")
