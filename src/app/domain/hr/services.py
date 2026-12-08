from __future__ import annotations

from advanced_alchemy.extensions.litestar import repository, service
from advanced_alchemy.extensions.litestar.providers import create_service_provider

from app.db import models as m


class DepartmentService(service.SQLAlchemyAsyncRepositoryService[m.Department]):
    class Repo(repository.SQLAlchemyAsyncRepository[m.Department]):
        model_type = m.Department

    repository_type = Repo


class EmployeeService(service.SQLAlchemyAsyncRepositoryService[m.Employee]):
    class Repo(repository.SQLAlchemyAsyncRepository[m.Employee]):
        model_type = m.Employee

    repository_type = Repo


provide_department_service = create_service_provider(
    DepartmentService, error_messages={"duplicate_key": "A department with this name already exists."}
)
provide_employee_service = create_service_provider(
    EmployeeService,
    error_messages={
        "duplicate_key": "Another employee already has this Employee ID.",
        "integrity": "This employee has payroll records and can't be deleted. Set them Inactive instead.",
    },
)
