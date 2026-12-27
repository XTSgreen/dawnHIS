"""药房发药 Outbox 公共取药看板投影回归测试。"""

import pytest
from django.core.management import call_command

from apps.billing import facade as billing
from apps.billing.models import FeeCatalogItem
from apps.kernel.models import OutboxEvent
from apps.kernel.models import Department
from apps.orders_med import facade as orders
from apps.orders_med.models import DrugCatalog, DrugInventoryBatch
from apps.patient_resource import facade as pr
from apps.realtime.models import PublicBoardProjection
from apps.gateway.services.dispense_orchestrator import dispense_with_billing_gate

from .test_gateway_integration import _prepare_dispense_case


@pytest.mark.django_db(transaction=True)
def test_pharmacy_dispense_outbox_projects_pharmacy_board_with_pickup_no():
    case = _prepare_dispense_case("phboard")
    billing.settle_charge(
        case["charge"]["charge_item_id"], actor=case["admin"],
        idempotency_key="phboard-settle",
    )
    result = dispense_with_billing_gate(
        case["pharmacist"], case["order"]["order_id"], warehouse_id="OPD_PHARM",
        idempotency_key="phboard-dispense",
    )
    assert result["pickup_no"].startswith("P")
    outbox = OutboxEvent.objects.filter(topic="MedicationDispensed").first()
    assert outbox is not None
    assert outbox.payload_json["pickup_no"] == result["pickup_no"]
    assert outbox.payload_json["display_seq"] == result["display_seq"]
    call_command("dawn_worker", "--once", verbosity=0)
    projection = PublicBoardProjection.objects.get(
        board_type="PHARMACY", source_event_id=outbox.id,
    )
    assert projection.ticket_no == result["pickup_no"]
    assert projection.status == "DISPENSED"
    assert projection.department_code == "ED"
