"""An app whose only models of its own are global (17tnw2bwgmt): with `organizations` their links are checked though it has no
tenant model; without, `organization_id` is only a number. It declares its models itself (`fresh_process`)."""

from bast import Model, field


class Hall(Model):
    title: str = field(max_length=40)
    organization_id: int | None

    class Meta:
        global_model = True


class Door(Model):
    title: str = field(max_length=40)
    organization_id: int | None
    hall: Hall | None
    hall_id: int | None

    class Meta:
        global_model = True
