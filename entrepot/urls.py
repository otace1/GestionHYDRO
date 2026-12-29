from django.urls import path
from . import views

urlpatterns = [
    path('', views.GestionEchantillonage.tableauechantillonnage, name='entrepot'),
    path('rapport-activite/', views.warehouse_activity_report, name='warehouse_activity_report'),
    path('rapport-activite/export/', views.start_warehouse_activity_export, name='warehouse_activity_export_start'),
    path('rapport-activite/export/<uuid:task_id>/status/', views.warehouse_activity_export_status, name='warehouse_activity_export_status'),
    path('rapport-activite/export/<uuid:task_id>/download/', views.warehouse_activity_export_download, name='warehouse_activity_export_download'),
    path('echantilloner/', views.GestionEchantillonage.echantilloner, name='echantilloner'),
    path('rechercher/', views.GestionEchantillonage.rechercheqrcode, name='rechercher'),
    path('rechercherre/', views.GestionEchantillonage.rechercherre, name='rechercherre'),
    path('dechargement/', views.GestionDechargement.tableaudechargement, name='dechargement'),
    path('dechargement/response', views.GestionDechargement.tableauDechargementResponse, name='tableauDechargementResponse'),
    # path('rapport/<int:pk>', views.impressionRapport, name='rapport'),
    path('rapport/<int:pk>', views.impressionRapport, name='rapport'),
    path('impressionRe/<int:pk>', views.impressionRe, name='impressionRe'),

    # Compteur
    path('c1/', views.GestionEchantillonage.c1, name='c1'),
    path('c2/', views.GestionEchantillonage.c2, name='c2'),

    path('echantillonage/', views.echantillonage, name='echantillonage'),  # Echantillonnage nouveau formulaire
    path('sampling-status/<str:task_id>/', views.sampling_task_status, name='sampling_task_status'),
    path('sampling-form/<int:pk>/', views.get_sampling_form, name='get_sampling_form'),
    # path('decharger/<int:pk>', views.dechargement, name='decharger'),  # Echantillonnage nouveau formulaire

    # Rapport d'echantillonage
    path('rapportechantillonage/<int:pk>', views.rapportechantillonage, name='rapportechantillonage'),
    path('printcert/<int:pk>', views.impressionCert, name='printcert'),

    # Seals Inspections
    path('seal/', views.sealinspection, name='seal-inspection'),
    path('detailseals/<int:pk>', views.detailseals, name='seal-details'),
    path('seals/<int:pk>', views.seals, name='seals'),
    path('choicetype/<int:pk>', views.choiceoftype, name='choiceoftype'),
    path('delete/<int:pk>', views.sealsdelete, name='sealsdelete'),
    path('update/<int:pk>', views.updateseals, name='sealsupdate'),

    # Tanker Inspection
    path('tanker/', views.tankerinspection, name='tanker-inspection'),
    path('compartiment/<int:pk>', views.compartiment, name='compartiment'),
    path('detailscompartiment/<int:pk>', views.detailscompartiment, name='compartiment-details'),
    path('compartimentinspection/', views.compartimentinspection, name='compartiment-inspection'),
    path('compartiment/delete/<int:pk>', views.compartimentdelete, name='compartimentdelete'),
    path('compartiment/update/<int:pk>', views.updatecompartiment, name='compartimentupdate'),
    path('meterafter/', views.meterafter, name='meterafter'),

    #Fonction for Kalemie particularity
    path('appurement_vol/', views.appurement_vol, name='appurement_vol'),


    # Shore
    path('shore/<int:pk>', views.shoreinspection, name='shore'),
    path('shore/inspection/', views.shore, name='shore-insp'),
    path('shore/tank/<int:pk>', views.shoretankbefore, name='shore-inspection'),
    path('shoredetails/<int:pk>', views.shoredetails, name='shore-details'),
    path('shoredelete/<int:pk>', views.shoredelete, name='shore-delete'),
    path('shoreupdate/<int:pk>', views.shoreupdate, name='shore-update'),

    # Shore After
    path('shore/inspection/after', views.shoreafter, name='shore-insp-after'),
    path('shore/tank/after/<int:pk>', views.shoretankafter, name='shore-inspection-after'),
    path('shoredetails/after/<int:pk>', views.shoredetailsafter, name='shore-details-after'),
    path('shoredelete/after/<int:pk>', views.shoredeleteafter, name='shore-delete-after'),
    path('shoreupdate/after/<int:pk>', views.shoreupdateafter, name='shore-update-after'),

    # Rapports
    path('inspection/', views.tableaurapports, name='tableaurapports'),
    path('inspection/response/', views.responseTableauRapports, name='responseTableauRapports'),

    # Report Validity Check
    # path('check/', views.reportCheck, name='reportCheck'),
    #
    # Nature du produit
    path('nature/<int:pk>', views.natureProduit, name='natureProduit'),

    path('nonconforme/', views.affichageProduitNonConforme, name='affichageProduitNonConforme'),  # Non conforme
    path('affichageEnAttenteRequisition/', views.affichageEnAttenteRequisition, name='affichageEnAttenteRequisition'),
    # En attente de requisition

    #Correction de la non conformite declarative
    path('correctionNonConformite/<int:pk>', views.correctionNonConformite, name='correctionConformiteProduit'),  # Non conforme

    #Inspection
    path('inspection/<int:pk>', views.inspection, name='inspection'),
    path('inspection-wizard/<int:pk>/<str:step>/', views.get_inspection_wizard, name='get_inspection_wizard'),
    path('inspection-wizard/<int:pk>/add-seal/', views.add_inspection_seal, name='add_inspection_seal'),
    path('inspection-wizard/delete-seal/<int:seal_pk>/', views.delete_inspection_seal, name='delete_inspection_seal'),
    path('inspection-wizard/<int:pk>/add-detail/', views.add_inspection_detail, name='add_inspection_detail'),
    path('inspection-wizard/delete-detail/<int:detail_pk>/', views.delete_inspection_detail, name='delete_inspection_detail'),
    path('inspection-wizard/<int:pk>/finalize/', views.finalize_inspection_wizard, name='finalize_inspection_wizard'),
    path('inspection/init/<int:pk>/', views.inspection_init, name='inspection_init'),
    path('inspection/submit/<int:pk>/', views.inspection_submit, name='inspection_submit'),
    path('affichageInspection/', views.affichageInspection, name='affichageInspection'), #En Attente d'inspection
    path('marquageInspectionWeb/', views.marquageInspectionWeb, name='marquageInspectionWeb'), #Marquer comme Inspecter

    #View pdf data
    path('view_pdf/', views.view_pdf, name='view_pdf'),

    #NonConformeGestion
    path('consignatedOk/<int:pk>', views.consignatedOk, name='consignatedOk'),
    path('refouleOk/<int:pk>', views.refouleOk, name='refouleOk'),

]
