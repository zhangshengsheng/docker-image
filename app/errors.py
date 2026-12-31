class JobCancelled(Exception):
    """任务被用户取消或服务正在关闭。"""


class UploadNotConfigured(RuntimeError):
    """未配置上传地址。"""
