from datetime import datetime, timedelta, timezone as dt_timezone

from rest_framework.test import APITestCase

from accounts.models import AffectationEntrepot, MyUser, Roles
from enreg.models import Cargaison, Entrepot, Importateur, Produit, Ville, Voie

WAITING = 'En attente requisition'
START = datetime(2026, 12, 1, 8, 0, tzinfo=dt_timezone.utc)


class CargoAPITestCase(APITestCase):
    """A warehouse user, two warehouses and a helper that registers cargo."""

    @classmethod
    def setUpTestData(cls):
        cls.user = MyUser.objects.create_user('entrepot_user', Roles.objects.create(pk=3, role='Entrepot'), 'test-password')
        cls.voie = Voie.objects.create(nomvoie='Route')
        cls.ville = Ville.objects.create(nomville='Ville test', province='Province test')
        cls.produit = Produit.objects.create(nomproduit='GASOIL')
        cls.alpha = Importateur.objects.create(nomimportateur='ALPHA PETROLE')
        cls.beta = Importateur.objects.create(nomimportateur='BETA ENERGIE')
        cls.entrepot = cls.make_entrepot('Entrepot A')
        cls.other_entrepot = cls.make_entrepot('Entrepot B')
        AffectationEntrepot.objects.create(username=cls.user, entrepot=cls.entrepot)

    @classmethod
    def make_entrepot(cls, name):
        return Entrepot.objects.create(nomentrepot=name, adresseentrepot='Adresse', ville=cls.ville)

    @classmethod
    def make_cargo(cls, plate, minutes=0, importateur=None, entrepot=None, etat=WAITING):
        cargo = Cargaison.objects.create(
            voie=cls.voie, frontiere=cls.ville, provenance='ZM', produit=cls.produit, volume=30,
            importateur=importateur or cls.alpha, entrepot=entrepot or cls.entrepot,
            immatriculation=plate, etat=etat,
        )
        # auto_now_add ignores a value given to create().
        Cargaison.objects.filter(pk=cargo.pk).update(dateheurecargaison=START + timedelta(minutes=minutes))
        return cargo

    def setUp(self):
        self.client.force_authenticate(self.user)
