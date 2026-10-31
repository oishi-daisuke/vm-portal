"""VM のプロファイル。利用者が指定できない値はここで固定する（REQ-207）。"""

VM_NAME = r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$"
MIN_MEMORY_MB = 256
MAX_MEMORY_MB = 256 * 1024
MAX_SNAPSHOTS = 5
MAX_BACKUPS = 3
MAX_DISKS = 4
# NFS の qcow2 は作成時に容量に比例して時間がかかり、PVE のストレージロックは約 60 秒で切れる
MAX_DISK_GB = 512


def choose_node(nodes, vms):
    """割り当て済みメモリが最も少ないノードを選ぶ。利用者はノードを指定できない。"""
    allocated = {node: 0 for node in nodes}
    for vm in vms:
        if vm.get("node") in allocated:
            allocated[vm["node"]] += int(vm.get("maxmem", 0))
    return min(nodes, key=lambda node: allocated[node])


def create_params(settings, vmid, name, memory_mb, disks_gb, iso_volid, bridge, tag):
    """VM の作成に渡す値。ここにない値は PVE へ渡さない。"""
    net = f"virtio,bridge={bridge}"
    if tag is not None:
        net += f",tag={tag}"
    params = {
        "vmid": vmid,
        "name": name,
        "memory": memory_mb,
        "cores": settings.vm_cores,
        "cpu": "x86-64-v2-AES",
        "machine": "q35",
        "ostype": "l26",
        "scsihw": "virtio-scsi-single",
        "boot": "order=scsi0;ide2",
        "net0": net,
        "ide2": f"{iso_volid},media=cdrom",
    }
    for index, size_gb in enumerate(disks_gb):
        params[f"scsi{index}"] = f"{settings.vm_storage}:{size_gb},format=qcow2,iothread=1"
    return params
