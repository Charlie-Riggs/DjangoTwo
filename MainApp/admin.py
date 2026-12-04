from django.contrib import admin

from MainApp.models import CompetitionAdministrator, Court, Facility

admin.site.site_header = "Waco Regional Pickleball"
admin.site.register([Facility, Court, CompetitionAdministrator])
