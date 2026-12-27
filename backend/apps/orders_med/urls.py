"""医嘱药房与给药安全路由：/api/v3/orders-med/"""

from django.urls import path

from .views.order_views import (
    ActivateOrderView, CancelDraftOrderView, CancelPlanView, DiscontinueOrderView,
    DispenseOrderView, EvaluateSafetyView, GeneratePlansView, LongPlanBindingView,
    OrderCollectionView, OrderDetailView, OrderPlansView, PartialDispenseView,
    PausePlanView, PlanCollectionView, PlanDetailView, PrnEligibilityView,
    ResumePlanView, ReviewOrderView, VerifyOrderView,
)
from .views.pharmacy_views import (
    CancelReturnView, DispenseDetailView, OrderDispensesView, ReceiveReturnView,
    RestockReturnView, ReturnCollectionView, ReturnDetailView,
)
from .views.recall_views import (
    AckRecallFeeAdjustmentView, AckRecallNoticeView, CloseRecallView,
    DispatchRecallNoticeView, ExecuteRecallReturnView, IssueRecallView, RecallCollectionView,
    RecallDetailView, RecallFeeAdjustmentView,
)
from .views.safety_views import (
    AdministrationCollectionView, AdministrationDetailView, DualSignSkinTestView,
    ExecuteAdministrationView, OrderSkinTestView, OverrideApprovalCollectionView,
    OverrideApprovalDetailView, RecordSkinTestView, RetrospectiveAdministrationView,
    RevokeOverrideApprovalView, SkinTestCollectionView, SkinTestDetailView, SkinTestGateView,
)

urlpatterns = [
    # 医嘱 CPOE / 核验 / 生效 / 停嘱 / 作废 / 审方 / 发药
    path("orders", OrderCollectionView.as_view(), name="om-orders"),
    path("orders/evaluate-safety", EvaluateSafetyView.as_view(), name="om-order-eval"),
    path("orders/<uuid:order_id>", OrderDetailView.as_view(), name="om-order-detail"),
    path("orders/<uuid:order_id>/verify", VerifyOrderView.as_view(), name="om-order-verify"),
    path("orders/<uuid:order_id>/activate", ActivateOrderView.as_view(), name="om-order-activate"),
    path("orders/<uuid:order_id>/discontinue", DiscontinueOrderView.as_view(), name="om-order-discontinue"),
    path("orders/<uuid:order_id>/cancel", CancelDraftOrderView.as_view(), name="om-order-cancel"),
    path("orders/<uuid:order_id>/review", ReviewOrderView.as_view(), name="om-order-review"),
    path("orders/<uuid:order_id>/dispense", DispenseOrderView.as_view(), name="om-order-dispense"),
    path("orders/<uuid:order_id>/partial-dispense", PartialDispenseView.as_view(),
         name="om-order-partial-dispense"),
    path("orders/<uuid:order_id>/long-plan-binding", LongPlanBindingView.as_view(),
         name="om-order-long-binding"),
    path("orders/<uuid:order_id>/plans", OrderPlansView.as_view(), name="om-order-plans"),
    path("orders/<uuid:order_id>/dispenses", OrderDispensesView.as_view(),
         name="om-order-dispenses"),
    path("orders/<uuid:order_id>/skin-tests", OrderSkinTestView.as_view(), name="om-order-skin-test"),
    path("orders/<uuid:order_id>/administrations", AdministrationCollectionView.as_view()),
    # 排程
    path("plans", PlanCollectionView.as_view(), name="om-plans"),
    path("plans/generate", GeneratePlansView.as_view(), name="om-plans-generate"),
    path("plans/<uuid:plan_id>", PlanDetailView.as_view(), name="om-plan-detail"),
    path("plans/<uuid:plan_id>/pause", PausePlanView.as_view(), name="om-plan-pause"),
    path("plans/<uuid:plan_id>/resume", ResumePlanView.as_view(), name="om-plan-resume"),
    path("plans/<uuid:plan_id>/cancel", CancelPlanView.as_view(), name="om-plan-cancel"),
    path("prn/eligibility", PrnEligibilityView.as_view(), name="om-prn-eligibility"),
    # 发药单与退药
    path("dispenses/<uuid:dispense_id>", DispenseDetailView.as_view(), name="om-dispense-detail"),
    path("returns", ReturnCollectionView.as_view(), name="om-returns"),
    path("returns/<uuid:return_id>", ReturnDetailView.as_view(), name="om-return-detail"),
    path("returns/<uuid:return_id>/receive", ReceiveReturnView.as_view(), name="om-return-receive"),
    path("returns/<uuid:return_id>/restock", RestockReturnView.as_view(), name="om-return-restock"),
    path("returns/<uuid:return_id>/cancel", CancelReturnView.as_view(), name="om-return-cancel"),
    # 批次召回闭环
    path("recalls", RecallCollectionView.as_view(), name="om-recalls"),
    path("recalls/<uuid:recall_id>", RecallDetailView.as_view(), name="om-recall-detail"),
    path("recalls/<uuid:recall_id>/issue", IssueRecallView.as_view(), name="om-recall-issue"),
    path("recalls/<uuid:recall_id>/notices", DispatchRecallNoticeView.as_view(),
         name="om-recall-notice"),
    path("recalls/notices/<uuid:notice_id>/ack", AckRecallNoticeView.as_view(),
         name="om-recall-notice-ack"),
    path("recalls/<uuid:recall_id>/return", ExecuteRecallReturnView.as_view(),
         name="om-recall-return"),
    path("recalls/<uuid:recall_id>/fee-adjustments", RecallFeeAdjustmentView.as_view(),
         name="om-recall-fee-adjustment"),
    path("fee-adjustments/<uuid:request_id>/ack", AckRecallFeeAdjustmentView.as_view(),
         name="om-recall-fee-ack"),
    path("recalls/<uuid:recall_id>/close", CloseRecallView.as_view(), name="om-recall-close"),
    # 皮试双签
    path("skin-tests", SkinTestCollectionView.as_view(), name="om-skin-tests"),
    path("skin-tests/order", OrderSkinTestView.as_view(), name="om-skin-test-order"),
    path("skin-tests/gate", SkinTestGateView.as_view(), name="om-skin-test-gate"),
    path("skin-tests/<uuid:skin_test_id>", SkinTestDetailView.as_view(), name="om-skin-test-detail"),
    path("skin-tests/<uuid:skin_test_id>/record", RecordSkinTestView.as_view(),
         name="om-skin-test-record"),
    path("skin-tests/<uuid:skin_test_id>/dual-sign", DualSignSkinTestView.as_view(),
         name="om-skin-test-dual-sign"),
    path("skin-tests/<uuid:skin_test_id>/sign", DualSignSkinTestView.as_view(),
         name="om-skin-test-sign"),
    # 独立审批令牌
    path("override-approvals", OverrideApprovalCollectionView.as_view(),
         name="om-override-approvals"),
    path("override-approvals/<str:approval_no>", OverrideApprovalDetailView.as_view(),
         name="om-override-approval-detail"),
    path("override-approvals/<str:approval_no>/revoke", RevokeOverrideApprovalView.as_view(),
         name="om-override-approval-revoke"),
    # 统一给药管道与补录
    path("medication-administrations/execute", ExecuteAdministrationView.as_view(),
         name="om-admin-execute"),
    path("medication-administrations/retrospective", RetrospectiveAdministrationView.as_view(),
         name="om-admin-retrospective"),
    path("medication-administrations/<uuid:mar_id>", AdministrationDetailView.as_view(),
         name="om-admin-detail"),
    path("medication-administrations", AdministrationCollectionView.as_view(),
         name="om-admin-list"),
]
