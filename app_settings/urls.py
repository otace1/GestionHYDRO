from django.urls import path

from app_settings import views

urlpatterns = [

    path('', views.app_settings, name='app_settings'),
    path('documents/', views.document_print_settings, name='settings_documents'),
    path('documents/logo/', views.document_logo_preview, name='settings_document_logo'),
    path('report-users/', views.report_user_options, name='settings_report_users'),
    path('reports/<int:pk>/', views.report_config_detail, name='settings_report_detail'),
    path('cities/', views.city_options, name='settings_city_options'),

]
