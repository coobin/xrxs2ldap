from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(slots=True)
class Department:
    id: str
    name: str
    parent_id: str | None = None
    manager_employee_id: str | None = None


@dataclass(slots=True)
class Employee:
    id: str
    username: str
    display_name: str
    email: str | None = None
    department_id: str | None = None
    title: str | None = None
    manager_employee_id: str | None = None
    first_name: str | None = None
    last_name: str | None = None
    phone: str | None = None
    work_number: str | None = None
    active: bool = True
    # 转正状态：薪人薪事「转正状态」字段，如「已转正」/「未转正」
    regular_status: str | None = None
    # 转正日期：薪人薪事「转正日期」字段，格式 YYYY-MM-DD
    regularization_date: str | None = None
    # 离职日期：薪人薪事「离职日期」字段，格式 YYYY-MM-DD
    resign_date: str | None = None
    # 入职日期：薪人薪事 entryDate 字段，格式 YYYY-MM-DD
    entry_date: str | None = None


@dataclass(slots=True)
class HrSnapshot:
    departments: list[Department] = field(default_factory=list)
    employees: list[Employee] = field(default_factory=list)
