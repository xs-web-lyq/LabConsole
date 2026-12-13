import pefile


def manifest(exe):
    with pefile.PE(str(exe)) as pe:
        assert pe.FILE_HEADER.Machine == 0x8664, "Not x64 Windows"
        for kind in pe.DIRECTORY_ENTRY_RESOURCE.entries:
            if kind.id == 24:
                entry = kind.directory.entries[0].directory.entries[0].data.struct
                return pe.get_data(entry.OffsetToData, entry.Size).decode("utf-8")
    raise AssertionError("Manifest missing")
