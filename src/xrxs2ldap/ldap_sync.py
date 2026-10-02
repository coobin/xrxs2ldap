from __future__ import annotations

import zlib
from collections import defaultdict
from dataclasses import dataclass

from ldap3 import ALL, BASE, MODIFY_REPLACE, Connection, Server, SUBTREE
from ldap3.utils.dn import escape_rdn

from xrxs2ldap.config import Settings
from xrxs2ldap.models import Department, Employee, HrSnapshot


@dataclass(slots=True)
class SyncStats:
    employees_created: int = 0
    employees_updated: int = 0
    employees_archived: int = 0
    employees_deleted: int = 0
    groups_created: int = 0
    groups_updated: int = 0
    groups_renamed: int = 0


@dataclass(slots=True)
class ExistingEmployeeIndex:
    by_employee_number: dict[str, str]
    by_mail: dict[str, list[str]]
    by_cn: dict[str, list[str]]
    by_uid: dict[str, list[str]]
    by_dn: dict[str, object]


@dataclass(slots=True)
class EmployeeDnMatch:
    dn: str | None
    priority: int


class LdapSyncService:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def sync(self, snapshot: HrSnapshot) -> SyncStats:
        stats = SyncStats()
        server = Server(self.settings.ldap_uri, get_info=ALL)
        connection = Connection(
            server,
            user=self.settings.ldap_bind_dn,
            password=self.settings.ldap_bind_password,
            auto_bind=True,
        )
        try:
            self._ensure_base_entries(connection)
            employee_dns, department_members = self._sync_employees(
                connection,
                snapshot.employees,
                snapshot.departments,
                stats,
            )
            synced_dns = set(employee_dns.values())
            self._sync_department_groups(connection, snapshot.departments, department_members, stats)
            if self.settings.archive_missing:
                self._delete_missing_employees(connection, synced_dns, stats)
            return stats
        finally:
            connection.unbind()

    def _ensure_base_entries(self, connection: Connection) -> None:
        self._ensure_entry(
            connection,
            self.settings.people_base_dn,
            ["top", "organizationalUnit"],
            {"ou": ["people"]},
        )
        self._ensure_entry(
            connection,
            self.settings.groups_base_dn,
            ["top", "organizationalUnit"],
            {"ou": ["groups"]},
        )

    def _sync_employees(
        self,
        connection: Connection,
        employees: list[Employee],
        departments: list[Department],
        stats: SyncStats,
    ) -> tuple[dict[str, str], dict[str, list[str]]]:
        employee_dns: dict[str, str] = {}
        department_members: dict[str, list[str]] = defaultdict(list)
        by_employee_id = {employee.id: employee for employee in employees}
        by_department_id = {department.id: department for department in departments}
        display_name_counts: dict[str, int] = defaultdict(int)
        for employee in employees:
            display_name_counts[employee.display_name] += 1
        existing = self._load_existing_employees(connection)
        planned_matches = [
            (employee, self._match_employee_dn(employee, existing, display_name_counts))
            for employee in employees
        ]
        resolved_uids = self._assign_uids(employees)
        claimed_dns: set[str] = set()
        claimed_uids: set[str] = set()

        def sort_key(item: tuple[Employee, EmployeeDnMatch]):
            emp, match = item
            existing_entry = existing.by_dn.get(match.dn) if match.dn else None
            current_uid = self._first_attr_value(existing_entry, "uid")
            new_uid = resolved_uids[emp.id]
            releasing_base = bool(current_uid and current_uid == emp.username and new_uid != emp.username)
            return (0 if releasing_base else 1, not emp.active, match.priority)

        for employee, match in sorted(planned_matches, key=sort_key):
            dn = match.dn
            if dn is not None and dn in claimed_dns:
                dn = None
            if dn is None and not employee.active:
                if not self._is_recent_resigned(employee):
                    continue

            existing_entry = existing.by_dn.get(dn) if dn is not None else None
            uid = resolved_uids[employee.id]
            if dn is None:
                dn = self._employee_dn_for_uid(uid)

            claimed_dns.add(dn)
            claimed_uids.add(uid)
            if employee.department_id and employee.active:
                department_members[employee.department_id].append(uid)
            attrs = self._employee_attributes(employee, by_employee_id, by_department_id, existing_entry, uid)
            changed, final_dn = self._upsert_entry(
                connection,
                dn,
                ["top", "person", "organizationalPerson", "inetOrgPerson"],
                attrs,
                log_label=f"employee {attrs['displayName'][0]} (uid={uid}, id={employee.id})",
            )
            if final_dn != dn:
                claimed_dns.discard(dn)
                claimed_dns.add(final_dn)
                existing.by_dn.pop(dn, None)
            employee_dns[employee.id] = final_dn
            if changed == "created":
                stats.employees_created += 1
                existing.by_dn[final_dn] = None
                existing.by_employee_number[employee.id] = final_dn
            elif changed == "updated":
                stats.employees_updated += 1
                if final_dn != dn:
                    existing.by_dn[final_dn] = None
                    existing.by_employee_number[employee.id] = final_dn
        return employee_dns, {key: sorted(set(value)) for key, value in department_members.items()}

    def _sync_department_groups(
        self,
        connection: Connection,
        departments: list[Department],
        department_members: dict[str, list[str]],
        stats: SyncStats,
    ) -> None:
        departments_by_id = {department.id: department for department in departments}
        name_counts: dict[tuple[str | None, str], int] = defaultdict(int)
        for department in departments:
            name_counts[self._department_sibling_name_key(department, departments_by_id)] += 1

        for department in sorted(
            departments,
            key=lambda item: self._department_depth(item, departments_by_id),
        ):
            group_name = self._department_group_name(department, departments_by_id, name_counts)
            group_dn = self._department_group_dn(department, departments_by_id, name_counts)
            group_dn, renamed = self._ensure_department_group_dn(
                connection,
                group_dn,
                group_name,
                department.id,
            )
            if renamed:
                stats.groups_renamed += 1
            changed = self._upsert_department_group(
                connection,
                group_dn,
                group_name,
                department.id,
                department.parent_id,
                department_members.get(department.id, []),
            )
            if changed == "created":
                stats.groups_created += 1
            elif changed == "updated":
                stats.groups_updated += 1

    def _ensure_department_group_dn(
        self,
        connection: Connection,
        desired_dn: str,
        group_name: str,
        department_id: str,
    ) -> tuple[str, bool]:
        """Keep a department group's DN aligned after a rename or re-parenting.

        The first metadata sync may find an existing group at its expected DN.
        Later HR changes are resolved by the stable department ID stored in
        description, so subscriptions do not follow a mutable department name.
        """
        if connection.search(desired_dn, "(objectClass=*)", attributes=["objectClass"], search_scope=BASE):
            return desired_dn, False

        connection.search(
            self.settings.groups_base_dn,
            "(objectClass=posixGroup)",
            search_scope=SUBTREE,
            attributes=["description"],
        )
        matches = [
            entry.entry_dn
            for entry in connection.entries
            if self._department_id_from_description(entry) == department_id
        ]
        if not matches:
            return desired_dn, False

        current_dn = matches[0]
        desired_rdn, desired_parent = desired_dn.split(",", 1)
        log_label = f"group {group_name} ({department_id})"
        if self.settings.dry_run:
            print(f"DRY-RUN rename {current_dn} -> {desired_dn}")
        else:
            if not connection.modify_dn(
                current_dn,
                desired_rdn,
                delete_old_dn=True,
                new_superior=desired_parent,
            ):
                raise RuntimeError(
                    f"Failed to move department group {current_dn} to {desired_dn}: {connection.result}"
                )
            self._log_change(
                action="renamed department group",
                label=log_label,
                dn=f"{current_dn} -> {desired_dn}",
                field_names=["cn", "parent"],
            )
        return (current_dn if self.settings.dry_run else desired_dn), True

    def _upsert_department_group(
        self,
        connection: Connection,
        dn: str,
        group_name: str,
        department_id: str,
        parent_department_id: str | None,
        member_uids: list[str],
    ) -> str:
        attrs = {
            "cn": [group_name],
            "gidNumber": [self._department_gid_number(department_id)],
            "description": self._department_group_description(
                department_id,
                parent_department_id,
            ),
        }
        if member_uids:
            attrs["memberUid"] = member_uids

        log_label = f"group {group_name} ({department_id})"
        if not connection.search(
            dn,
            "(objectClass=*)",
            attributes=["memberUid", "description", "gidNumber"],
            search_scope=BASE,
        ):
            self._add_entry(connection, dn, ["top", "posixGroup"], attrs, log_label)
            return "created"

        entry = connection.entries[0]
        existing = sorted(str(value) for value in entry["memberUid"].values) if "memberUid" in entry else []
        expected = sorted(member_uids)
        existing_description = sorted(str(value) for value in entry["description"].values) if "description" in entry else []
        expected_description = sorted(attrs["description"])
        existing_gid = sorted(str(value) for value in entry["gidNumber"].values) if "gidNumber" in entry else []
        expected_gid = sorted(attrs["gidNumber"])
        if existing == expected and existing_description == expected_description and existing_gid == expected_gid:
            return "unchanged"

        changes = {
            "memberUid": [(MODIFY_REPLACE, member_uids)],
            "description": [(MODIFY_REPLACE, attrs["description"])],
            "gidNumber": [(MODIFY_REPLACE, attrs["gidNumber"])],
        }
        if self.settings.dry_run:
            print(f"DRY-RUN modify {dn}: {changes}")
        else:
            if not connection.modify(dn, changes):
                raise RuntimeError(f"Failed to modify {dn}: {connection.result}")
            self._log_change(
                action="updated",
                label=log_label,
                dn=dn,
                field_names=sorted(changes),
            )
        return "updated"

    def _department_group_description(
        self,
        department_id: str,
        parent_department_id: str | None,
    ) -> list[str]:
        return [
            "xrxsManaged=true",
            f"xrxsDepartmentId={department_id}",
            f"xrxsParentDepartmentId={parent_department_id or ''}",
        ]

    def _department_id_from_description(self, entry: object) -> str | None:
        if entry is None or "description" not in entry:
            return None
        for value in entry["description"].values:
            text = str(value).strip()
            if text.startswith("xrxsDepartmentId="):
                department_id = text.split("=", 1)[1].strip()
                if department_id:
                    return department_id
        return None

    def _employee_attributes(
        self,
        employee: Employee,
        by_employee_id: dict[str, Employee],
        by_department_id: dict[str, Department],
        existing_entry,
        uid: str,
    ) -> dict[str, list[str]]:
        surname = employee.last_name or employee.display_name[:1] or employee.username
        given_name = employee.first_name or employee.display_name
        cn = employee.display_name
        display_name = employee.display_name

        # Preserve an existing disambiguated LDAP name such as "李珊(销管)"
        # so duplicate display names do not collapse back to the raw HR name.
        if existing_entry is not None:
            existing_cn = self._first_attr_value(existing_entry, "cn")
            existing_display_name = self._first_attr_value(existing_entry, "displayName")
            if existing_cn and existing_cn != employee.display_name:
                cn = existing_cn
                if not existing_display_name:
                    display_name = existing_cn
            if existing_display_name and existing_display_name != employee.display_name:
                display_name = existing_display_name

        employee_type = "active" if employee.active else "inactive"
        # Do not auto-reactivate manually deactivated LDAP users.
        existing_employee_type = self._first_attr_value(existing_entry, "employeeType")
        if employee.active and existing_employee_type and existing_employee_type.lower() in {"deactive", "inactive"}:
            employee_type = existing_employee_type

        attrs: dict[str, list[str]] = {
            "cn": [cn],
            "sn": [surname],
            "uid": [uid],
            "employeeNumber": [employee.work_number or employee.id],
            "givenName": [given_name],
            "displayName": [display_name],
            "employeeType": [employee_type],
        }
        if employee.email:
            attrs["mail"] = [employee.email]
        if employee.department_id:
            attrs["departmentNumber"] = [employee.department_id]
            attrs["ou"] = [self._department_rdn_value(employee.department_id)]
        if employee.title:
            attrs["title"] = [employee.title]
        if employee.regular_status:
            # 转正状态写入 businessCategory（inetOrgPerson 标准属性，无需扩展 schema）
            attrs["businessCategory"] = [employee.regular_status]
        if employee.phone:
            attrs["telephoneNumber"] = [employee.phone]
        desc_parts = []
        if employee.resign_date:
            desc_parts.append(f"resign:{employee.resign_date}")
        if employee.entry_date:
            desc_parts.append(f"entry:{employee.entry_date}")
        if employee.regularization_date:
            desc_parts.append(f"regularization:{employee.regularization_date}")
        if desc_parts:
            attrs["description"] = [";".join(desc_parts)]

        manager_id = None
        if employee.department_id:
            dept = by_department_id.get(employee.department_id)
            while dept:
                if dept.manager_employee_id:
                    manager_id = dept.manager_employee_id
                    break
                if dept.parent_id:
                    dept = by_department_id.get(dept.parent_id)
                else:
                    break
        if not manager_id:
            manager_id = employee.manager_employee_id

        if manager_id:
            manager = by_employee_id.get(manager_id)
            if manager:
                attrs["manager"] = [self._employee_dn(manager.display_name)]
        return attrs

    def _delete_missing_employees(
        self,
        connection: Connection,
        synced_dns: set[str],
        stats: SyncStats,
    ) -> None:
        connection.search(
            search_base=self.settings.people_base_dn,
            search_filter="(objectClass=inetOrgPerson)",
            search_scope=SUBTREE,
            attributes=["employeeNumber", "uid", "cn"],
        )
        for entry in connection.entries:
            dn = entry.entry_dn
            if dn in synced_dns:
                continue
            emp_num = self._first_attr_value(entry, "employeeNumber")
            if not emp_num:
                # Skip entries without employeeNumber (service/admin accounts)
                continue
            display = self._first_attr_value(entry, "cn") or self._first_attr_value(entry, "uid") or dn
            if self.settings.dry_run:
                print(f"DRY-RUN delete missing employee {display} (employeeNumber={emp_num}) -> {dn}")
            else:
                if not connection.delete(dn):
                    raise RuntimeError(f"Failed to delete {dn}: {connection.result}")
                self._log_change(
                    action="deleted employee",
                    label=f"{display} (employeeNumber={emp_num})",
                    dn=dn,
                    field_names=[],
                )
            stats.employees_deleted += 1

    def _ensure_entry(
        self,
        connection: Connection,
        dn: str,
        object_classes: list[str],
        attributes: dict[str, list[str]],
    ) -> None:
        if connection.search(dn, "(objectClass=*)", attributes=["objectClass"], search_scope=BASE):
            return
        self._add_entry(connection, dn, object_classes, attributes)

    def _is_recent_resigned(self, employee: Employee) -> bool:
        if not employee.resign_date:
            return False
        try:
            from datetime import date, timedelta
            resign_d = date.fromisoformat(employee.resign_date)
            return resign_d >= date.today() - timedelta(days=90)
        except ValueError:
            return False

    def _upsert_entry(
        self,
        connection: Connection,
        dn: str,
        object_classes: list[str],
        attributes: dict[str, list[str]],
        log_label: str,
    ) -> tuple[str, str]:
        if not connection.search(dn, "(objectClass=*)", attributes=list(attributes), search_scope=BASE):
            self._add_entry(connection, dn, object_classes, attributes, log_label)
            return "created", dn

        entry = connection.entries[0]
        changes: dict[str, list[tuple[int, list[str]]]] = {}
        for attr, desired in attributes.items():
            existing = sorted(str(value) for value in entry[attr].values) if attr in entry else []
            expected = sorted(desired)
            if existing != expected:
                changes[attr] = [(MODIFY_REPLACE, desired)]

        final_dn = dn
        # If DN starts with uid= and uid attribute changes, rename the RDN first
        if dn.startswith("uid=") and "uid" in changes:
            desired_uid = attributes["uid"][0]
            current_rdn = dn.split(",", 1)[0]
            desired_rdn = f"uid={escape_rdn(desired_uid)}"
            if current_rdn != desired_rdn:
                parent_dn = dn.split(",", 1)[1]
                new_dn = f"{desired_rdn},{parent_dn}"
                if self.settings.dry_run:
                    print(f"DRY-RUN rename {dn} -> {desired_rdn}")
                else:
                    if not connection.modify_dn(dn, desired_rdn):
                        raise RuntimeError(f"Failed to rename {dn} to {desired_rdn}: {connection.result}")
                    self._log_change(
                        action="renamed RDN",
                        label=log_label,
                        dn=dn,
                        field_names=["uid"],
                    )
                final_dn = new_dn

        if not changes:
            return "unchanged", final_dn

        if self.settings.dry_run:
            print(f"DRY-RUN modify {final_dn}: {changes}")
        else:
            if not connection.modify(final_dn, changes):
                raise RuntimeError(f"Failed to modify {final_dn}: {connection.result}")
            self._log_change(
                action="updated",
                label=log_label,
                dn=final_dn,
                field_names=sorted(changes),
            )
        return "updated", final_dn

    def _add_entry(
        self,
        connection: Connection,
        dn: str,
        object_classes: list[str],
        attributes: dict[str, list[str]],
        log_label: str | None = None,
    ) -> None:
        if self.settings.dry_run:
            print(f"DRY-RUN add {dn}: {attributes}")
            return
        non_empty_attributes = {
            key: value
            for key, value in attributes.items()
            if value
        }
        if not connection.add(dn, object_classes, non_empty_attributes):
            raise RuntimeError(f"Failed to add {dn}: {connection.result}")
        self._log_change(
            action="created",
            label=log_label or dn,
            dn=dn,
            field_names=sorted(attributes),
        )

    def _department_rdn_value(self, department_id: str) -> str:
        return f"dept-{department_id}"

    def _department_group_name(
        self,
        department: Department,
        departments_by_id: dict[str, Department],
        name_counts: dict[tuple[str | None, str], int],
    ) -> str:
        base_name = self._department_group_base_name(department)
        if name_counts[self._department_sibling_name_key(department, departments_by_id)] <= 1:
            return base_name
        return f"{base_name}-{department.id[:8]}"

    def _department_group_base_name(self, department: Department) -> str:
        return department.name

    def _department_group_dn(
        self,
        department: Department,
        departments_by_id: dict[str, Department],
        name_counts: dict[tuple[str | None, str], int],
    ) -> str:
        path = self._department_group_path(department, departments_by_id)
        rdns = [
            f"cn={escape_rdn(self._department_group_name(item, departments_by_id, name_counts))}"
            for item in reversed(path)
        ]
        return f"{','.join(rdns)},{self.settings.groups_base_dn}"

    def _department_group_path(
        self,
        department: Department,
        departments_by_id: dict[str, Department],
    ) -> list[Department]:
        path = [department]
        seen_ids = {department.id}
        current = department
        while current.parent_id:
            parent = departments_by_id.get(current.parent_id)
            if parent is None or parent.id in seen_ids:
                break
            path.append(parent)
            seen_ids.add(parent.id)
            current = parent
        return list(reversed(path))

    def _department_depth(
        self,
        department: Department,
        departments_by_id: dict[str, Department],
    ) -> int:
        return len(self._department_group_path(department, departments_by_id))

    def _department_sibling_name_key(
        self,
        department: Department,
        departments_by_id: dict[str, Department],
    ) -> tuple[str | None, str]:
        parent_id = department.parent_id if department.parent_id in departments_by_id else None
        return (parent_id, self._department_group_base_name(department))

    def _department_gid_number(self, department_id: str) -> str:
        return str(100000 + zlib.crc32(department_id.encode("utf-8")) % 800000)

    def _employee_dn(self, display_name: str) -> str:
        return f"cn={escape_rdn(display_name)},{self.settings.people_base_dn}"

    def _employee_dn_for_uid(self, uid: str) -> str:
        return f"uid={escape_rdn(uid)},{self.settings.people_base_dn}"

    def _log_change(
        self,
        action: str,
        label: str,
        dn: str,
        field_names: list[str],
    ) -> None:
        print(
            f"{action} {label}: fields={', '.join(field_names)} dn={dn}"
        )

    def _first_attr_value(self, entry: object, attr: str) -> str | None:
        if entry is None or attr not in entry:
            return None
        values = [str(value).strip() for value in entry[attr].values if str(value).strip()]
        if not values:
            return None
        return values[0]

    def _load_existing_employees(self, connection: Connection) -> ExistingEmployeeIndex:
        connection.search(
            search_base=self.settings.people_base_dn,
            search_filter="(objectClass=inetOrgPerson)",
            search_scope=SUBTREE,
            attributes=["cn", "displayName", "mail", "uid", "employeeNumber"],
        )

        by_employee_number: dict[str, str] = {}
        by_mail: dict[str, list[str]] = defaultdict(list)
        by_cn: dict[str, list[str]] = defaultdict(list)
        by_uid: dict[str, list[str]] = defaultdict(list)
        by_dn: dict[str, object] = {}

        for entry in connection.entries:
            dn = entry.entry_dn
            by_dn[dn] = entry

            if "employeeNumber" in entry:
                for value in entry["employeeNumber"].values:
                    text = str(value).strip()
                    if text:
                        by_employee_number[text] = dn

            if "mail" in entry:
                for value in entry["mail"].values:
                    text = str(value).strip().lower()
                    if text:
                        by_mail[text].append(dn)

            if "cn" in entry:
                for value in entry["cn"].values:
                    text = str(value).strip()
                    if text:
                        by_cn[text].append(dn)

            if "uid" in entry:
                for value in entry["uid"].values:
                    text = str(value).strip()
                    if text:
                        by_uid[text].append(dn)

        return ExistingEmployeeIndex(
            by_employee_number=by_employee_number,
            by_mail=dict(by_mail),
            by_cn=dict(by_cn),
            by_uid=dict(by_uid),
            by_dn=by_dn,
        )

    def _match_employee_dn(
        self,
        employee: Employee,
        existing: ExistingEmployeeIndex,
        display_name_counts: dict[str, int],
    ) -> EmployeeDnMatch:
        if employee.work_number:
            current_dn = existing.by_employee_number.get(employee.work_number)
            if current_dn:
                return EmployeeDnMatch(dn=current_dn, priority=0)

        current_dn = existing.by_employee_number.get(employee.id)
        if current_dn:
            return EmployeeDnMatch(dn=current_dn, priority=0)

        if employee.email:
            mail_matches = existing.by_mail.get(employee.email.lower(), [])
            if len(mail_matches) == 1:
                return EmployeeDnMatch(dn=mail_matches[0], priority=1)
            if len(mail_matches) > 1:
                raise RuntimeError(
                    f"Ambiguous LDAP match for {employee.display_name}: multiple entries share mail "
                    f"{employee.email}: {mail_matches}"
                )

        if display_name_counts.get(employee.display_name, 0) > 1:
            return EmployeeDnMatch(dn=None, priority=3)

        cn_matches = existing.by_cn.get(employee.display_name, [])
        if len(cn_matches) == 1:
            matched_dn = cn_matches[0]
            matched_entry = existing.by_dn.get(matched_dn)
            if self._can_claim_legacy_cn_match(matched_entry):
                return EmployeeDnMatch(dn=matched_dn, priority=2)
            return EmployeeDnMatch(dn=None, priority=3)
        if len(cn_matches) > 1:
            raise RuntimeError(
                f"Ambiguous LDAP match for {employee.display_name}: multiple entries share cn "
                f"{employee.display_name}: {cn_matches}"
            )

        return EmployeeDnMatch(dn=None, priority=3)

    def _can_claim_legacy_cn_match(self, entry: object) -> bool:
        if entry is None:
            return False

        if "employeeNumber" in entry:
            for value in entry["employeeNumber"].values:
                if str(value).strip():
                    return False

        if "mail" in entry:
            for value in entry["mail"].values:
                if str(value).strip():
                    return False

        return True

    def _assign_uids(self, employees: list[Employee]) -> dict[str, str]:
        by_username: dict[str, list[Employee]] = defaultdict(list)
        for emp in employees:
            by_username[emp.username].append(emp)

        assigned_uids: dict[str, str] = {}
        used_uids: set[str] = set()

        for base_uid in sorted(by_username.keys()):
            emps = by_username[base_uid]
            # Active employees first, then by entry_date (newer first), then by id
            emps.sort(key=lambda e: (
                not e.active,
                e.entry_date or "",
                e.id
            ))

            for idx, emp in enumerate(emps):
                if idx == 0 and emp.active:
                    candidate = base_uid
                else:
                    suffix = emp.work_number or emp.id[:8]
                    candidate = f"{base_uid}-{suffix}"

                final_uid = candidate
                counter = 2
                while final_uid in used_uids:
                    suffix = emp.work_number or emp.id[:8]
                    final_uid = f"{base_uid}-{suffix}-{counter}"
                    counter += 1

                used_uids.add(final_uid)
                assigned_uids[emp.id] = final_uid

        return assigned_uids

    def _resolve_employee_uid(
        self,
        employee: Employee,
        existing: ExistingEmployeeIndex,
        existing_entry,
        claimed_uids: set[str],
        dn: str | None,
        planned_uid_by_dn: dict[str, str],
    ) -> str:
        base_uid = employee.username
        uid_matches = existing.by_uid.get(base_uid, [])
        if not uid_matches and base_uid not in claimed_uids:
            return base_uid
        if dn is not None and uid_matches == [dn] and base_uid not in claimed_uids:
            return base_uid
        if base_uid not in claimed_uids and self._uid_will_be_released(base_uid, uid_matches, dn, planned_uid_by_dn):
            return base_uid

        suffix = employee.work_number or employee.id[:8]
        candidate = f"{base_uid}-{suffix}"
        counter = 2
        while candidate in claimed_uids or existing.by_uid.get(candidate):
            candidate = f"{base_uid}-{suffix}-{counter}"
            counter += 1
        return candidate

    def _uid_will_be_released(
        self,
        uid: str,
        uid_matches: list[str],
        dn: str | None,
        planned_uid_by_dn: dict[str, str],
    ) -> bool:
        if not uid_matches:
            return True

        for owner_dn in uid_matches:
            if dn is not None and owner_dn == dn:
                continue
            if planned_uid_by_dn.get(owner_dn) == uid:
                return False
            if owner_dn not in planned_uid_by_dn:
                return False

        return True
