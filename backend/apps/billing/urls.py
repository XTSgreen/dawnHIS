"""模块 07 路由：/api/v3/billing/"""

from django.urls import path

from .views.charge_views import (
    CatalogCollectionView, ChargeActionView, ChargeCollectionView, ChargeDetailView,
    ChargePriceView, DispenseGateView, EncounterStateView,
)
from .views.deposit_views import (
    DepositAdjustView, DepositBalanceView, DepositCreditView, DepositDebitView,
    DepositNotifyView,
)
from .views.execution_views import (
    ExecutionConfirmView, ExecutionVerifyView, SpecimenCheckView,
)
from .views.insurance_views import (
    EligibilityView, SettlementActionView, SettlementCollectionView,
    SettlementDetailView,
)
from .views.refund_views import (
    RefundActionView, RefundCollectionView, RefundDetailView,
)
from .views.shift_views import (
    DailyCloseCollectionView, DailyCloseDetailView, LateAttributionView,
    ShiftAdjustmentView, ShiftCloseView, ShiftOpenView, ShiftReconcileView,
)

urlpatterns = [
    # 收费目录、计价、费用项、统一重算与发药资金闸门
    path("catalog", CatalogCollectionView.as_view(), name="billing-catalog"),
    path("pricing/price", ChargePriceView.as_view(), name="billing-price"),
    path("charges/price", ChargePriceView.as_view(), name="billing-charge-price"),
    path("charges", ChargeCollectionView.as_view(), name="billing-charges"),
    path("charges/<uuid:charge_id>", ChargeDetailView.as_view(), name="billing-charge-detail"),
    path("charges/<uuid:charge_id>/<str:action>", ChargeActionView.as_view(),
         name="billing-charge-action"),
    path("encounters/<uuid:encounter_id>/financial-state", EncounterStateView.as_view(),
         name="billing-encounter-state"),
    path("encounters/<uuid:encounter_id>/state", EncounterStateView.as_view(),
         name="billing-encounter-state-alias"),
    path("encounters/<uuid:encounter_id>/recompute", EncounterStateView.as_view(),
         name="billing-encounter-recompute"),
    path("dispense-gate", DispenseGateView.as_view(), name="billing-dispense-gate"),
    path("dispense-eligibility", DispenseGateView.as_view(), name="billing-dispense-eligibility"),
    # 医保资格、单向结算、回调与对账
    path("insurance/eligibility/validate", EligibilityView.as_view(),
         name="billing-insurance-eligibility-validate"),
    path("insurance/settlements", SettlementCollectionView.as_view(),
         name="billing-settlements"),
    path("settlements/<str:settle_no>", SettlementDetailView.as_view(),
         name="billing-settlement-detail-alias"),
    path("settlements/<str:settle_no>/<str:action>", SettlementActionView.as_view(),
         name="billing-settlement-action-alias"),
    path("insurance/settlements/<str:settle_no>", SettlementDetailView.as_view(),
         name="billing-settlement-detail"),
    path("insurance/settlements/<str:settle_no>/<str:action>", SettlementActionView.as_view(),
         name="billing-settlement-action"),
    path("settlements", SettlementCollectionView.as_view(), name="billing-settlements-alias"),
    # 渠道退款与部分退幂等
    path("refunds", RefundCollectionView.as_view(), name="billing-refunds"),
    path("refunds/<str:refund_id>", RefundDetailView.as_view(), name="billing-refund-detail"),
    path("refunds/<str:refund_id>/<str:action>", RefundActionView.as_view(),
         name="billing-refund-action"),
    # 预交金
    path("deposits", DepositCreditView.as_view(), name="billing-deposits"),
    path("deposits/credit", DepositCreditView.as_view(), name="billing-deposit-credit"),
    path("deposits/debit", DepositDebitView.as_view(), name="billing-deposit-debit"),
    path("deposits/adjust", DepositAdjustView.as_view(), name="billing-deposit-adjust"),
    path("deposits/balance", DepositBalanceView.as_view(), name="billing-deposit-balance"),
    path("deposits/channel-notify", DepositNotifyView.as_view(), name="billing-deposit-notify"),
    # 班次封账、迟到归属、调整与日结
    path("shifts/open", ShiftOpenView.as_view(), name="billing-shift-open"),
    path("shifts/<uuid:shift_id>/close", ShiftCloseView.as_view(), name="billing-shift-close"),
    path("shifts/<uuid:shift_id>/reconcile", ShiftReconcileView.as_view(),
         name="billing-shift-reconcile"),
    path("shifts/late-attribution", LateAttributionView.as_view(), name="billing-late-attribution"),
    path("shifts/attribute-late", LateAttributionView.as_view(),
         name="billing-attribute-late-alias"),
    path("shifts/adjustments", ShiftAdjustmentView.as_view(), name="billing-shift-adjustments"),
    path("shifts/adjust", ShiftAdjustmentView.as_view(), name="billing-shift-adjust"),
    path("daily-close", DailyCloseCollectionView.as_view(), name="billing-daily-close"),
    path("daily-close/seal", DailyCloseCollectionView.as_view(), name="billing-daily-seal"),
    path("daily-close/<str:business_date>", DailyCloseDetailView.as_view(),
         name="billing-daily-close-detail"),
    # 执行确认证据核验
    path("execution/verify", ExecutionVerifyView.as_view(), name="billing-execution-verify"),
    path("execution/evidence", ExecutionVerifyView.as_view(), name="billing-execution-evidence"),
    path("execution/confirm", ExecutionConfirmView.as_view(), name="billing-execution-confirm"),
    path("execution/specimen-check", SpecimenCheckView.as_view(),
         name="billing-execution-specimen-check"),
]
