using GongyuPcUploader.Models;

namespace GongyuPcUploader.Services;

public sealed class UploadException : Exception
{
    public UploadException(string message) : base(message) { }
}

public sealed class DuplicateRoomException : Exception
{
    public CloudHouseRecord Record { get; }

    public DuplicateRoomException(CloudHouseRecord record)
        : base($"该房源已存在：{record.RoomKey}")
    {
        Record = record;
    }
}
