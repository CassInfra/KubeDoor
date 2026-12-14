"""vmagent 抓取任务在 master 里的存储与接口（/api/admin/vmagent-jobs）。"""

from .api import Service, register_routes

__all__ = ['Service', 'register_routes']
