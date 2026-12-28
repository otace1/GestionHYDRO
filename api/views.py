import datetime
import decimal
import json
import math
import uuid

from django.contrib.auth import get_user_model, authenticate
from django.core.exceptions import ObjectDoesNotExist
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.db.models import Q, Value, CharField, When, Case
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.encoding import force_str
from django_countries.data import COUNTRIES
from rest_framework import status, viewsets, exceptions
from rest_framework.authtoken.models import Token
from rest_framework.decorators import api_view, APIView, permission_classes
from rest_framework.generics import GenericAPIView
from rest_framework.permissions import AllowAny
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework_simplejwt.tokens import RefreshToken

from accounts.models import MyUser, UserActivityLog, AffectationVille, AffectationEntrepot
from entrepot.calculs import *
from entrepot.numrappech import numRappEch
from entrepot.dashboard import warehouse_cargo
from labo.codeLabo import codeLabo
from labo.numCq import numCq
from shydro.numact import num_cert_inspection
from .infiniteScroll import CustomPagination
from .serializers import *


@api_view(['POST'])
@permission_classes([AllowAny])
def loginApiView(request):
    """
    Primary Login Endpoint: POST /api/auth/login/
    Validates user credentials and returns Django JWT tokens.
    """
    username = request.data.get('username')
    password = request.data.get('password')

    if not username or not password:
        return Response({'error': 'Username and password are required'}, status=status.HTTP_400_BAD_REQUEST)

    user = authenticate(username=username, password=password)

    if user is None:
        # Log failure attempt
        UserActivityLog.objects.create(
            username_snapshot=username,
            action="Auth Failure",
            description=f"Failed login attempt for user: {username}",
            status="failed"
        )
        return Response({'error': 'Invalid credentials'}, status=status.HTTP_401_UNAUTHORIZED)

    # Generate Simple JWT tokens
    refresh = RefreshToken.for_user(user)

    # Custom claims (id, username, role)
    refresh['username'] = user.username
    refresh['role'] = user.role.role if user.role else None

    # Log success
    UserActivityLog.objects.create(
        user=user,
        username_snapshot=user.username,
        action="Login SUCCESS",
        description="User authenticated successfully via Django JWT",
    )

    return Response({
        'refresh': str(refresh),
        'access': str(refresh.access_token),
        'user': {
            'id': user.id,
            'username': user.username,
            'full_name': user.get_full_name(),
            'role': user.role.role if user.role else None
        }
    }, status=status.HTTP_200_OK)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def logoutApiView(request):
    """
    Optional Logout Endpoint: POST /api/auth/logout/
    Blacklists the refresh token.
    """
    try:
        refresh_token = request.data.get("refresh")
        token = RefreshToken(refresh_token)
        token.blacklist()

        UserActivityLog.objects.create(
            user=request.user,
            username_snapshot=request.user.username,
            action="Logout SUCCESS",
            description="User logged out and refresh token blacklisted",
        )
        return Response(status=status.HTTP_205_RESET_CONTENT)
    except Exception as e:
        return Response({'error': str(e)}, status=status.HTTP_400_BAD_REQUEST)


class AddCargo(APIView):
    queryset = Cargaison.objects.all()
    serializer_class = CargaisonSerializer

    def post(self, request):
        user = request.user.id

        data = request.data
        voie = Voie.objects.get(nomvoie=data['voie'])
        voie = voie.idvoie
        frontiere = Ville.objects.get(nomville=data['frontiere'])
        frontiere = frontiere.idville
        typeunitetransport = TypeUniteTransport.objects.get(unitetransport=data['typeunitetransport'])
        typeunitetransport = typeunitetransport.idunite
        provenance = data['provenance']
        # Get the key of the provenance value in dict
        a = COUNTRIES
        key = [k for k, v in a.items() if v == provenance]
        provenance = key[0]
        print('VOIE: ',data['voie'])
        print('FRONTIERE: ',data['frontiere'])
        print('UNITE: ',data['typeunitetransport'])
        print('PROVE: ',data['provenance'])
        print('IMPORT: ',data['importateur'])
        print('ENTREPOT: ',data['entrepot'])
        print('PROD: ',data['produit'])


        importateur = Importateur.objects.get(nomimportateur=data['importateur'])
        importateur = importateur.idimportateur
        entrepot = Entrepot.objects.get(nomentrepot=data['entrepot'])
        entrepot = entrepot.identrepot
        immatriculation = data['immatriculation']
        produit = Produit.objects.get(nomproduit=data['produit'])
        produit = produit.idproduit
        volume = decimal.Decimal(data['volume'])

        # Validation for Camion citerne volume limit
        type_unite_obj = TypeUniteTransport.objects.get(unitetransport=data['typeunitetransport'])
        if type_unite_obj.unitetransport.strip().upper() == "CAMION CITERNE" and volume > 40:
            return Response({'error': 'Pour un Camion citerne, le volume ne peut pas dépasser 40.'}, status=status.HTTP_400_BAD_REQUEST)

        volume15 = data['volume15']
        volume20 = data['volume20']
        tonnagevide = data['tonnagevide']
        tonnageair = data['tonnageair']
        declaration = data['declaration']
        transitaire = data['transitaire']

        if volume15:
            if volume20:
                if tonnagevide:
                    if tonnageair:
                        volume15 = decimal.Decimal(data['volume15'])
                        volume20 = decimal.Decimal(data['volume20'])
                        tonnagevide = decimal.Decimal(data['tonnagevide'])
                        tonnageair = decimal.Decimal(data['tonnageair'])
                        data = {
                            'voie': voie,
                            'frontiere': frontiere,
                            'typeunitetransport': typeunitetransport,
                            'provenance': provenance,
                            'importateur': importateur,
                            'entrepot': entrepot,
                            'immatriculation': immatriculation,
                            'produit': produit,
                            'volume': volume,
                            'volume15': volume15,
                            'volume20': volume20,
                            'tonnagevide': tonnagevide,
                            'tonnageair': tonnageair,
                            'declaration': declaration,
                            'transitaire':transitaire,
                            'user': user,
                        }
                    else:
                        volume15 = decimal.Decimal(data['volume15'])
                        volume20 = decimal.Decimal(data['volume20'])
                        tonnagevide = decimal.Decimal(data['tonnagevide'])
                        data = {
                            'voie': voie,
                            'frontiere': frontiere,
                            'typeunitetransport': typeunitetransport,
                            'provenance': provenance,
                            'importateur': importateur,
                            'entrepot': entrepot,
                            'immatriculation': immatriculation,
                            'produit': produit,
                            'volume': volume,
                            'volume15': volume15,
                            'volume20': volume20,
                            'tonnagevide': tonnagevide,
                            'declaration': declaration,
                            'transitaire': transitaire,
                            'user': user,
                        }
                else:
                    if tonnageair:
                        volume15 = decimal.Decimal(data['volume15'])
                        volume20 = decimal.Decimal(data['volume20'])
                        tonnageair = decimal.Decimal(data['tonnageair'])
                        data = {
                            'voie': voie,
                            'frontiere': frontiere,
                            'typeunitetransport': typeunitetransport,
                            'provenance': provenance,
                            'importateur': importateur,
                            'entrepot': entrepot,
                            'immatriculation': immatriculation,
                            'produit': produit,
                            'volume': volume,
                            'volume15': volume15,
                            'volume20': volume20,
                            'tonnageair': tonnageair,
                            'declaration': declaration,
                            'transitaire': transitaire,
                            'user': user,
                        }
                    else:
                        volume15 = decimal.Decimal(data['volume15'])
                        volume20 = decimal.Decimal(data['volume20'])
                        data = {
                            'voie': voie,
                            'frontiere': frontiere,
                            'typeunitetransport': typeunitetransport,
                            'provenance': provenance,
                            'importateur': importateur,
                            'entrepot': entrepot,
                            'immatriculation': immatriculation,
                            'produit': produit,
                            'volume': volume,
                            'volume15': volume15,
                            'volume20': volume20,
                            'declaration': declaration,
                            'transitaire': transitaire,
                            'user': user,
                        }
            else:
                if tonnagevide:
                    if tonnageair:
                        volume15 = decimal.Decimal(data['volume15'])
                        tonnagevide = decimal.Decimal(data['tonnagevide'])
                        tonnageair = decimal.Decimal(data['tonnageair'])
                        data = {
                            'voie': voie,
                            'frontiere': frontiere,
                            'typeunitetransport': typeunitetransport,
                            'provenance': provenance,
                            'importateur': importateur,
                            'entrepot': entrepot,
                            'immatriculation': immatriculation,
                            'produit': produit,
                            'volume': volume,
                            'volume15': volume15,
                            'tonnagevide': tonnagevide,
                            'tonnageair': tonnageair,
                            'declaration': declaration,
                            'transitaire': transitaire,
                            'user': user,
                        }
                    else:
                        volume15 = decimal.Decimal(data['volume15'])
                        tonnagevide = decimal.Decimal(data['tonnagevide'])
                        data = {
                            'voie': voie,
                            'frontiere': frontiere,
                            'typeunitetransport': typeunitetransport,
                            'provenance': provenance,
                            'importateur': importateur,
                            'entrepot': entrepot,
                            'immatriculation': immatriculation,
                            'produit': produit,
                            'volume': volume,
                            'volume15': volume15,
                            'tonnagevide': tonnagevide,
                            'declaration': declaration,
                            'transitaire': transitaire,
                            'user': user,
                        }
                else:
                    if tonnageair:
                        volume15 = decimal.Decimal(data['volume15'])
                        tonnageair = decimal.Decimal(data['tonnageair'])
                        data = {
                            'voie': voie,
                            'frontiere': frontiere,
                            'typeunitetransport': typeunitetransport,
                            'provenance': provenance,
                            'importateur': importateur,
                            'entrepot': entrepot,
                            'immatriculation': immatriculation,
                            'produit': produit,
                            'volume': volume,
                            'volume15': volume15,
                            'tonnageair': tonnageair,
                            'declaration': declaration,
                            'transitaire': transitaire,
                            'user': user,
                        }
                    else:
                        volume15 = decimal.Decimal(data['volume15'])
                        data = {
                            'voie': voie,
                            'frontiere': frontiere,
                            'typeunitetransport': typeunitetransport,
                            'provenance': provenance,
                            'importateur': importateur,
                            'entrepot': entrepot,
                            'immatriculation': immatriculation,
                            'produit': produit,
                            'volume': volume,
                            'volume15': volume15,
                            'declaration': declaration,
                            'transitaire': transitaire,
                            'user': user,
                        }
        else:
            if volume20:
                if tonnagevide:
                    if tonnageair:
                        volume20 = decimal.Decimal(data['volume20'])
                        tonnagevide = decimal.Decimal(data['tonnagevide'])
                        tonnageair = decimal.Decimal(data['tonnageair'])
                        data = {
                            'voie': voie,
                            'frontiere': frontiere,
                            'typeunitetransport': typeunitetransport,
                            'provenance': provenance,
                            'importateur': importateur,
                            'entrepot': entrepot,
                            'immatriculation': immatriculation,
                            'produit': produit,
                            'volume': volume,
                            'volume20': volume20,
                            'tonnagevide': tonnagevide,
                            'tonnageair': tonnageair,
                            'declaration': declaration,
                            'transitaire': transitaire,
                            'user': user,
                        }
                    else:
                        volume20 = decimal.Decimal(data['volume20'])
                        tonnagevide = decimal.Decimal(data['tonnagevide'])
                        data = {
                            'voie': voie,
                            'frontiere': frontiere,
                            'typeunitetransport': typeunitetransport,
                            'provenance': provenance,
                            'importateur': importateur,
                            'entrepot': entrepot,
                            'immatriculation': immatriculation,
                            'produit': produit,
                            'volume': volume,
                            'volume20': volume20,
                            'tonnagevide': tonnagevide,
                            'declaration': declaration,
                            'transitaire': transitaire,
                            'user': user,
                        }
                else:
                    if tonnageair:
                        volume20 = decimal.Decimal(data['volume20'])
                        tonnageair = decimal.Decimal(data['tonnageair'])
                        data = {
                            'voie': voie,
                            'frontiere': frontiere,
                            'typeunitetransport': typeunitetransport,
                            'provenance': provenance,
                            'importateur': importateur,
                            'entrepot': entrepot,
                            'immatriculation': immatriculation,
                            'produit': produit,
                            'volume': volume,
                            'volume20': volume20,
                            'tonnageair': tonnageair,
                            'declaration': declaration,
                            'transitaire': transitaire,
                            'user': user,
                        }
                    else:
                        data = {
                            'voie': voie,
                            'frontiere': frontiere,
                            'typeunitetransport': typeunitetransport,
                            'provenance': provenance,
                            'importateur': importateur,
                            'entrepot': entrepot,
                            'immatriculation': immatriculation,
                            'produit': produit,
                            'volume': volume,
                            'declaration': declaration,
                            'transitaire': transitaire,
                            'user': user,
                        }
            else:
                if tonnagevide:
                    if tonnageair:
                        tonnagevide = decimal.Decimal(data['tonnagevide'])
                        tonnageair = decimal.Decimal(data['tonnageair'])
                        data = {
                            'voie': voie,
                            'frontiere': frontiere,
                            'typeunitetransport': typeunitetransport,
                            'provenance': provenance,
                            'importateur': importateur,
                            'entrepot': entrepot,
                            'immatriculation': immatriculation,
                            'produit': produit,
                            'volume': volume,
                            'tonnagevide': tonnagevide,
                            'tonnageair': tonnageair,
                            'declaration': declaration,
                            'transitaire': transitaire,
                            'user': user,
                        }
                    else:
                        tonnagevide = decimal.Decimal(data['tonnagevide'])
                        data = {
                            'voie': voie,
                            'frontiere': frontiere,
                            'typeunitetransport': typeunitetransport,
                            'provenance': provenance,
                            'importateur': importateur,
                            'entrepot': entrepot,
                            'immatriculation': immatriculation,
                            'produit': produit,
                            'volume': volume,
                            'tonnagevide': tonnagevide,
                            'declaration': declaration,
                            'transitaire': transitaire,
                            'user': user,
                        }
                else:
                    if tonnageair:
                        tonnageair = decimal.Decimal(data['tonnageair'])
                        data = {
                            'voie': voie,
                            'frontiere': frontiere,
                            'typeunitetransport': typeunitetransport,
                            'provenance': provenance,
                            'importateur': importateur,
                            'entrepot': entrepot,
                            'immatriculation': immatriculation,
                            'produit': produit,
                            'volume': volume,
                            'tonnageair': tonnageair,
                            'declaration': declaration,
                            'transitaire': transitaire,
                            'user': user,
                        }
                    else:
                        data = {
                            'voie': voie,
                            'frontiere': frontiere,
                            'typeunitetransport': typeunitetransport,
                            'provenance': provenance,
                            'importateur': importateur,
                            'entrepot': entrepot,
                            'immatriculation': immatriculation,
                            'produit': produit,
                            'volume': volume,
                            'declaration': declaration,
                            'transitaire': transitaire,
                            'user': user,
                        }

        serializer = CargaisonSerializer(data=data)
        if serializer.is_valid():
            # data = serializer.data
            qrcode = str(uuid.uuid4())
            etat = "En attente requisition"
            instance = serializer.save(qrcode=qrcode, etat=etat)

            UserActivityLog.objects.create(
                user=request.user,
                action="Data creation",
                description="User has created new import record successfully",
            )

            context = {'qrcode': qrcode, 'idcargaison': instance.idcargaison}
            return Response(context, status=status.HTTP_200_OK)
        else:
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    def get(self, request):

        data = Cargaison.objects.all().order_by('dateheurecargaison')
        serializer = CargaisonSerializer(data, many=True)
        return Response(serializer.data)



class TypeVoie(APIView):
    queryset = Voie.objects.all()
    serializer_class = VoieSerializer

    # permission_classes = [HasAPIKey]

    def get(self, request):
        data = Voie.objects.all()
        serializer = VoieSerializer(data, many=True)
        return Response(serializer.data)


class NomFrontiere(APIView):
    queryset = Ville.objects.all().order_by('nomville')
    serializer_class = FrontiereSerializer

    # permission_classes = [HasAPIKey]

    def get(self, request):
        data = Ville.objects.all().order_by('nomville')
        serializer = FrontiereSerializer(data, many=True)
        return Response(serializer.data)


class TypeUnite(APIView):
    queryset = TypeUniteTransport.objects.all()
    serializer_class = UniteSerializer

    def get(self, request):
        data = TypeUniteTransport.objects.all()
        serializer = UniteSerializer(data, many=True)
        return Response(serializer.data)


class NomFournisseur(APIView):
    queryset = Importateur.objects.all().order_by('nomimportateur')
    serializer_class = FournisseurSerializer

    # permission_classes = [HasAPIKey]

    def get(self, request):
        data = Importateur.objects.all().order_by('nomimportateur')
        serializer = FournisseurSerializer(data, many=True)
        return Response(serializer.data)


class NomEntrepot(APIView):
    queryset = Entrepot.objects.all().order_by('nomentrepot')
    serializer_class = EntrepotSerializer

    # permission_classes = [HasAPIKey]

    def get(self, request):
        data = Entrepot.objects.all().order_by('nomentrepot')
        serializer = EntrepotSerializer(data, many=True)
        return Response(serializer.data)


class TypeProduit(APIView):
    queryset = Produit.objects.all()
    serializer_class = ProduitSerializer

    # permission_classes = [HasAPIKey]

    def get(self, request):
        data = Produit.objects.all()
        print(data)
        serializer = ProduitSerializer(data, many=True)
        return Response(serializer.data)


class GetQrcode(APIView):
    queryset = Cargaison.objects.all()
    serializer_class = CargaisonSerializer

    def get(self, request, pk):
        data = Cargaison.objects.get(idcargaison=pk)
        data = data.qrcode
        context = {'qrcode': data}
        return Response(context, status=status.HTTP_200_OK)


class Provenance(APIView):
    queryset = Cargaison.objects.all()

    def get(self, request):
        data = list(map(force_str, COUNTRIES.values()))  # Convert __proxy__ to regular strings
        json_data = json.dumps(data, ensure_ascii=False)
        response = JsonResponse(json.loads(json_data), safe=False)
        response['Content-Type'] = 'application/json; charset=utf-8'
        return response



class GetCargoList(APIView):
    queryset = Cargaison.objects.all()
    serializer_class = CargaisonSerializer

    # permission_classes = [HasAPIKey]
    def get(self, request):
        data = Cargaison.objects.all()
        serializer = CargaisonSerializer(data, many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)


class GetCargoCount(APIView):
    queryset = Cargaison.objects.all()
    serializer_class = CargaisonSerializer

    def get(self, request):
        y = datetime.date.today()
        year = y.year
        month = y.month
        annual = Cargaison.objects.filter(dateheurecargaison__year=year).count()
        monthly = Cargaison.objects.filter(dateheurecargaison__month=month).count()
        context = {
            'annual': annual,
            'monthly': monthly
        }
        return Response(context, status=status.HTTP_200_OK)


class UserViewSerializer(viewsets.ModelViewSet):
    # permission_classes = [HasAPIKey]
    serializer_class = UserSerializer
    queryset = get_user_model().objects.all()


class AuthUserApiView(GenericAPIView):
    permission_classes = [IsAuthenticated]
    def get(self, request):
        user = request.user
        serializer = UserSerializer(user)
        return Response({'user': serializer.data})


@api_view(['POST'])
def verificationQrCode(request):
    context = request.data['qrCode']
    try:
        c=Cargaison.objects.get(qrcode=context)
        
        dateEchantillonnage = c.date_echantillon or "Pas d'infos"
        dateReceptionLabo = c.date_reception_labo or "Pas d'infos"
        dateInspection = c.date_inspection or "Pas d'infos"

        data = {
                    'date':c.dateheurecargaison,
                    'fournisseur':c.nom_importateur,
                    'entrepot': c.nom_entrepot,
                    'volume':c.volume,
                    'dateEchantillonnage':dateEchantillonnage,
                    'dateReceptionLabo':dateReceptionLabo,
                    'dateHeureAnalyseLabo':c.dateHeureAnalyseLabo,
                    'dateDechargement':c.dateDechargement,
                    'dateInspection':dateInspection,
                }
    except:
        data = {
                    'date':"Pas d'infos",
                    'fournisseur':"Pas d'infos",
                    'entrepot': "Pas d'infos",
                    'volume':"Pas d'infos",
                    'dateEchantillonnage':"Pas d'infos",
                    'dateReceptionLabo':"Pas d'infos",
                    'dateHeureAnalyseLabo':"Pas d'infos",
                    'dateDechargement':"Pas d'infos",
                    'dateInspection':"Pas d'infos",
                }
        return Response(data, status=status.HTTP_404_NOT_FOUND)
    return Response(data, status=status.HTTP_200_OK)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def showDataSaved(request):
    user = request.user.id
    c = Cargaison.objects.filter(user=user).order_by('-dateheurecargaison')
    list = []
    for data in c:
        context = {
            "dateheurecargaison":data.dateheurecargaison,
            "importateur":data.nom_importateur,
            "entrepot":data.nom_entrepot,
            "immatriculation":data.immatriculation,
            "volume":data.volume,
        }
        list.append(context)
    return Response(list, status=status.HTTP_200_OK)

@api_view(['GET'])
@permission_classes([IsAuthenticated])
def attenteEchantillonnage(request):
    user = request.user.id
    c = Cargaison.objects.filter(etat="En attente d'echantillonage", entrepot__affectationentrepot__username_id=user).count()
    context = {'count':c}
    return Response(context, status=status.HTTP_200_OK)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def attenteInspection(request):
    user = request.user.id
    c = Cargaison.objects.filter(etatInspection=True, entrepot__affectationentrepot__username_id=user).count()
    context = {'count':c}
    return Response(context, status=status.HTTP_200_OK)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def attenteDechargement(request):
    user = request.user.id
    c = Cargaison.objects.filter(
                Q(etat='En attente de dechargement') | Q(Q(etat='Conforme aux exigences'))).filter(
                entrepot__affectationentrepot__username_id=user).count()
    context = {'count':c}
    return Response(context, status=status.HTTP_200_OK)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def attenteRequisition(request):
    user = request.user.id
    c = Cargaison.objects.filter(etat='En attente requisition',entrepot__affectationentrepot__username_id=user).count()
    context = {'count':c}
    return Response(context, status=status.HTTP_200_OK)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def attenteRequisitionListe(request):
    user = request.user.id
    search_query = request.GET.get('search', '')
    
    data = Cargaison.objects.filter(
        etat="En attente requisition",
        entrepot__affectationentrepot__username_id=user
    ).only(
        'idcargaison', 'numdos', 'numreq', 'dateheurecargaison',
        'nom_importateur', 'immatriculation', 'nom_produit', 'volume'
    )

    if search_query:
        data = data.filter(
            Q(immatriculation__icontains=search_query) |
            Q(nom_importateur__icontains=search_query) |
            Q(nom_produit__icontains=search_query) |
            Q(numdos__icontains=search_query) |
            Q(numreq__icontains=search_query)
        )

    data = data.order_by('-dateheurecargaison')

    # Apply pagination
    paginator = CustomPagination()
    paginated_cargaisons = paginator.paginate_queryset(data, request)

    serializer = CargaisonSerializer(paginated_cargaisons, many=True)
    return paginator.get_paginated_response(serializer.data)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def scanEchantillonnage(request):
    user = request.user.id
    qrCode = request.data['qrCode']
    try:
        c=Cargaison.objects.get(qrcode=qrCode,entrepot__affectationentrepot__username_id=user)
        if c.etat == "En attente d'echantillonage":
            context = {'id':c.idcargaison}
            return Response(context,status=status.HTTP_200_OK)
        else:
            return Response(status=status.HTTP_403_FORBIDDEN)
    except:
        return Response(status=status.HTTP_404_NOT_FOUND)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def scanInspection(request):
    user = request.user.id
    qrCode = request.data['qrCode']
    try:
        c=Cargaison.objects.get(qrcode=qrCode)
        stat = "Pending"
        # qs = Cargaison.objects.filter(etatInspection=True, entrepot__affectationentrepot__username_id=user).order_by(
        #     '-dateheurecargaison')
        if c.etatInspection is True:
            context = {
                'id':c.idcargaison,
                'status': stat
            }
            return Response(context,status=status.HTTP_200_OK)
        else:
            return Response(status=status.HTTP_403_FORBIDDEN)
    except:
        return Response(status=status.HTTP_404_NOT_FOUND)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def scanDechargement(request):
    user = request.user.id
    qrCode = request.data['qrCode']
    try:
        c=Cargaison.objects.get(qrcode=qrCode)
        # qs = Cargaison.objects.filter(Q(etat='Conforme aux exigences') | Q(etat='En attente de dechargement'),
        #                               Q(voie__idvoie=1) | Q(voie__idvoie=2) | Q(voie__idvoie=3), before=False,
        #                               entrepot__affectationentrepot__username_id=id).order_by('-dateheurecargaison')
        if c.etat == "En attente de dechargement" or c.etat == 'Conforme aux exigences':
            context = {'id':c.idcargaison}
            return Response(context,status=status.HTTP_200_OK)
        else:
            return Response(status=status.HTTP_403_FORBIDDEN)
    except:
        return Response(status=status.HTTP_404_NOT_FOUND)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def enregistrementEchantillonnage(request):
    if request.user.role_id not in (1, 3, 9):
        return Response(status=status.HTTP_403_FORBIDDEN)
    cargo_id = str(request.data.get('id', ''))
    matriculeAgent = str(request.data.get('matriculeAgent', '')).strip()
    methodeUtilisee = str(request.data.get('methodeUtilisee', '')).strip()
    qte = request.data.get('qte')
    if (not cargo_id.isdecimal() or len(cargo_id) > 10 or not matriculeAgent
            or not methodeUtilisee or len(matriculeAgent) > 256 or len(methodeUtilisee) > 256):
        return Response(status=status.HTTP_400_BAD_REQUEST)
    try:
        quantity = float(qte)
        if not math.isfinite(quantity) or quantity <= 0:
            return Response(status=status.HTTP_400_BAD_REQUEST)
    except (TypeError, ValueError):
        return Response(status=status.HTTP_400_BAD_REQUEST)
    try:
        with transaction.atomic():
            c = warehouse_cargo(request.user).select_related('entrepot__ville').select_for_update().get(pk=cargo_id)
            if c.etat != "En attente d'echantillonage" or Entrepot_echantillon.objects.filter(idcargaison=c).exists():
                return Response(status=status.HTTP_409_CONFLICT)
            numrappech = numRappEch(c, c.entrepot.ville)
            c.rapechctrl = 1
            c.etatInspection = True
            c.etat = 'Echantillonner'
            c.save(update_fields=['etat', 'rapechctrl', 'etatInspection'])
            e = Entrepot_echantillon.objects.create(
                idcargaison=c, numrappechauto=numrappech, matricule=matriculeAgent,
                methodeutilisee=methodeUtilisee, qte=str(qte),
            )
            UserActivityLog.objects.create(
                user=request.user, action='Sample Data creation',
                description=f'User has created a new sampling record for {c.idcargaison} successfully',
            )
        context = {
            'qrCode':c.qrcode,
            'numDossier':c.numdos,
            'numRappEch': numrappech,
            'nomClient':c.nom_importateur,
            'entrepot': c.nom_entrepot,
            'qteLabo': qte,
            'natureMarchandise':'PRODUIT PETROLIER',
            'marqueProduit': c.nom_produit,
            'qteMarchandise': c.volume,
            'origine':c.provenance.name,
            'immatriculation':c.immatriculation,
            'methodeEchantillonnage':methodeUtilisee,
            'matriculeAgent':matriculeAgent,
        }

        return Response(context,status=status.HTTP_200_OK)
    except Cargaison.DoesNotExist:
        return Response(status=status.HTTP_404_NOT_FOUND)
    except IntegrityError:
        return Response(status=status.HTTP_409_CONFLICT)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def cargaisonEchantillonnageList(request):
    user_id = request.user.id
    search_query = request.GET.get('search', '')

    # Pre-fetch allowed entrepots for the user to avoid joins in the main query
    entrepot_ids = AffectationEntrepot.objects.filter(username_id=user_id).values_list('entrepot_id', flat=True)

    data = Cargaison.objects.filter(
        etat="En attente d'echantillonage",
        entrepot_id__in=entrepot_ids
    ).values(
        'idcargaison', 'numdos', 'numreq', 'dateheurecargaison',
        'nom_importateur', 'immatriculation', 'nom_produit', 'volume'
    ).order_by('-dateheurecargaison')

    if search_query:
        data = data.filter(
            Q(immatriculation__icontains=search_query) |
            Q(nom_importateur__icontains=search_query) |
            Q(nom_produit__icontains=search_query) |
            Q(numdos__icontains=search_query) |
            Q(numreq__icontains=search_query)
        )

    # Configure pagination
    page_size = int(request.GET.get('pagination', 5))
    requested_page = int(request.GET.get('page', 1))
    if requested_page <= 0:
        requested_page = 1

    paginator = Paginator(data, page_size)
    paginated_data = paginator.get_page(requested_page)

    result_list = [
        {
            "id": values['idcargaison'],
            "numdos": values['numdos'],
            "requisition": values['numreq'],
            "dateheurecargaison": values['dateheurecargaison'].date() if values['dateheurecargaison'] else None,
            "importateur": values['nom_importateur'],
            "immatriculation": values['immatriculation'],
            "produit": values['nom_produit'],
            "volume": values['volume'],
        }
        for values in paginated_data
    ]

    return Response({"last_response": result_list})


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def cargaisonListeDechargement(request):
    user_id = request.user.id
    search_query = request.GET.get('search', '')

    entrepot_ids = AffectationEntrepot.objects.filter(username_id=user_id).values_list('entrepot_id', flat=True)

    data = Cargaison.objects.filter(
        etat='Conforme aux exigences', before=False,
        entrepot_id__in=entrepot_ids
    ).values(
        'idcargaison', 'numdos', 'numreq', 'dateheurecargaison',
        'nom_importateur', 'immatriculation', 'nom_produit', 'volume'
    ).order_by('-dateheurecargaison')

    if search_query:
        data = data.filter(
            Q(immatriculation__icontains=search_query) |
            Q(nom_importateur__icontains=search_query) |
            Q(nom_produit__icontains=search_query) |
            Q(numdos__icontains=search_query) |
            Q(numreq__icontains=search_query)
        )

    # Configure pagination
    page_size = int(request.GET.get('pagination', 5))
    requested_page = int(request.GET.get('page', 1))
    if requested_page <= 0:
        requested_page = 1

    paginator = Paginator(data, page_size)
    paginated_data = paginator.get_page(requested_page)

    result_list = [
        {
            "id": values['idcargaison'],
            "numdos": values['numdos'],
            "requisition": values['numreq'],
            "dateheurecargaison": values['dateheurecargaison'].date() if values['dateheurecargaison'] else None,
            "importateur": values['nom_importateur'],
            "immatriculation": values['immatriculation'],
            "produit": values['nom_produit'],
            "volume": values['volume'],
        }
        for values in paginated_data
    ]

    return Response({"last_response": result_list})


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def cargaisonInspectionList(request):
    user_id = request.user.id
    search_query = request.GET.get('search', '')

    # Pre-fetch user's ville to determine status logic early
    try:
        affectation_ville = AffectationVille.objects.select_related('ville').get(username_id=user_id)
        user_ville_nom = affectation_ville.ville.nomville
    except AffectationVille.DoesNotExist:
        user_ville_nom = None

    if user_ville_nom == "KALEMIE":
        status_appurement = Value("Appurement")
        status_other = Value("Pending")
    else:
        status_appurement = Value("Pending")
        status_other = Value("Pending")

    entrepot_ids = AffectationEntrepot.objects.filter(username_id=user_id).values_list('entrepot_id', flat=True)

    data = Cargaison.objects.filter(
        etatInspection=True,
        entrepot_id__in=entrepot_ids
    ).annotate(
        status=Case(
            When(entrepot__ville__nomville="KALEMIE", then=status_appurement),
            When(entrepot__ville__isnull=False, then=status_other),
            default=Value("No Ville"),
            output_field=CharField()
        )
    ).values(
        'idcargaison', 'numdos', 'numreq', 'dateheurecargaison',
        'nom_importateur', 'immatriculation', 'nom_produit', 'volume', 'status'
    ).order_by('-dateheurecargaison')

    if search_query:
        data = data.filter(
            Q(immatriculation__icontains=search_query) |
            Q(nom_importateur__icontains=search_query) |
            Q(nom_produit__icontains=search_query) |
            Q(numdos__icontains=search_query) |
            Q(numreq__icontains=search_query)
        )

    # Configure pagination
    page_size = int(request.GET.get('pagination', 5))
    requested_page = int(request.GET.get('page', 1))
    if requested_page <= 0:
        requested_page = 1

    paginator = Paginator(data, page_size)
    paginated_data = paginator.get_page(requested_page)

    result_list = [
        {
            "id": values['idcargaison'],
            "numdos": values['numdos'],
            "requisition": values['numreq'],
            "dateheurecargaison": values['dateheurecargaison'].date() if values['dateheurecargaison'] else None,
            "importateur": values['nom_importateur'],
            "immatriculation": values['immatriculation'],
            "produit": values['nom_produit'],
            "volume": values['volume'],
            "status": values['status'],
        }
        for values in paginated_data
    ]

    return Response({"last_response": result_list})


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def cargaisonRequisitionList(request):
    user_id = request.user.id
    search_query = request.GET.get('search', '')

    entrepot_ids = AffectationEntrepot.objects.filter(username_id=user_id).values_list('entrepot_id', flat=True)

    data = Cargaison.objects.filter(
        etat="En attente requisition",
        entrepot_id__in=entrepot_ids
    ).values(
        'idcargaison', 'numdos', 'numreq', 'dateheurecargaison',
        'nom_importateur', 'immatriculation', 'nom_produit', 'volume'
    ).order_by('-dateheurecargaison')

    if search_query:
        data = data.filter(
            Q(immatriculation__icontains=search_query) |
            Q(nom_importateur__icontains=search_query) |
            Q(nom_produit__icontains=search_query) |
            Q(numdos__icontains=search_query) |
            Q(numreq__icontains=search_query)
        )

    # Configure pagination
    page_size = int(request.GET.get('pagination', 5))
    requested_page = int(request.GET.get('page', 1))
    if requested_page <= 0:
        requested_page = 1

    paginator = Paginator(data, page_size)
    paginated_data = paginator.get_page(requested_page)

    result_list = [
        {
            "id": values['idcargaison'],
            "dateheurecargaison": values['dateheurecargaison'].date() if values['dateheurecargaison'] else None,
            "importateur": values['nom_importateur'],
            "immatriculation": values['immatriculation'],
            "produit": values['nom_produit'],
            "volume": values['volume'],
        }
        for values in paginated_data
    ]

    return Response({"last_response": result_list})



@api_view(['POST'])
@permission_classes([IsAuthenticated])
def sealsInspection(request):
    id = request.data['id']
    manifoldnumber = request.data['manifoldnumber']
    sealstate = request.data['sealstate']
    cargaison = Cargaison.objects.get(idcargaison=id)
    sealState = SealState.objects.get(sealstate=sealstate)
    a = InspectionSeal(manifoldnumber=manifoldnumber,sealstate=sealState,idcargaison=cargaison)
    a.save()

    UserActivityLog.objects.create(
        user=request.user,
        action="Inspection Started",
        description=f"User has created a new record regarding Seal Inspection for the record {cargaison.idcargaison}",
    )

    context = {
        'id':id
    }
    return Response(context,status=status.HTTP_200_OK)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def tankerInspection(request):
    id = request.data['id']
    cargaison = Cargaison.objects.get(idcargaison=id)
    densite = request.data['densite']
    temperature = request.data['temperature']
    try:
        innageIn = request.data['innageIn']
    except:
        innageIn = 'N/A'
    volumeIn = request.data['volumeIn']
    tempIn = request.data['volumeIn']
    weightIn = request.data['volumeIn']

    cargaison.densite_inspection = densite
    cargaison.temperature_inspection = temperature
    cargaison.date_inspection = datetime.datetime.now()
    cargaison.save(update_fields=['densite_inspection', 'temperature_inspection', 'date_inspection'])

    try:
        i = Inspection(idcargaison=cargaison,dens=densite,temp=temperature,innagein=innageIn, volumein=volumeIn, tempin=tempIn,weightin=weightIn, dateinspection=datetime.datetime.now())
        i.save()

        UserActivityLog.objects.create(
            user=request.user,
            action="Tanker Inspection Completed",
            description=f"User has created a new record regarding Tanker Inspection for the record {cargaison.idcargaison}",
        )

    except:
        data = Inspection.objects.get(idcargaison=cargaison)
        data.dens = densite
        data.temp = temperature
        data.innagein = innageIn
        data.volumein = volumeIn
        data.tempin = tempIn
        data.weightin = weightIn
        data.dateinspection = datetime.datetime.now()
        data.save(update_fields=['dens', 'temp', 'innagein', 'volumein', 'tempin', 'weightin', 'dateinspection'])

        UserActivityLog.objects.create(
            user=request.user,
            action="Tanker Inspection Completed",
            description=f"User has created a new record regarding Tanker Inspection for the record {cargaison.idcargaison}",
        )

    context = {
        'id':id
    }
    return Response(context,status=status.HTTP_200_OK)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def compartimentInspection(request):
    id = request.data['id']
    inspection = Inspection.objects.get(idcargaison=id)
    tempComp = request.data['tempComp']
    compartDenom = request.data['compartDenom']
    sealNumber = request.data['sealNumber']
    sealState = request.data['sealState']
    sealState = SealState.objects.get(sealstate=sealState)
    innage = request.data['innage']

    # Check if 'meterafter' is a valid number or convert it to 0 if it's None or empty.
    if innage is None or not str(innage).isnumeric():
        innage = 0

    gov = request.data['gov']

    #Calcul dens a 15
    densite = inspection.dens
    temperature = inspection.temp
    d = densite15(temperature,densite) #Den a 15
    v = vcf(d,tempComp) #VFC
    g = gsv(v, gov) #GSV
    m = mtv(g,d) #MTV
    a = mta(g,d) #MTA

    # Update denormalized fields in Cargaison
    c = inspection.idcargaison
    c.gov_total = float(c.gov_total or 0) + float(gov)
    c.gsv_total = float(c.gsv_total or 0) + float(g)
    c.mtv_total = float(c.mtv_total or 0) + float(m)
    c.mta_total = float(c.mta_total or 0) + float(a)
    c.save(update_fields=['gov_total', 'gsv_total', 'mtv_total', 'mta_total'])

    compartimentData = Compartiment(idinspection=inspection,tempcomp=tempComp,compart=compartDenom,sealNumber=sealNumber,innage=innage,sealstate=sealState,
                                    gsv=g,vcf=v,mtv=m,mta=a,gov=gov)
    compartimentData.save()
    context = {
        'id':id
    }

    UserActivityLog.objects.create(
        user=request.user,
        action="Compartiment Inspection Completed",
        description=f"User has created a new record regarding Compartiment Inspection for the record {id}",
    )

    return Response(context,status=status.HTTP_200_OK)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def marquageInspection(request):
    id = request.data['id']
    c = Cargaison.objects.get(idcargaison=id)
    c.etatInspection = 0
    c.save(update_fields=['etatInspection'])
    context = {
        'id': id
    }

    UserActivityLog.objects.create(
        user=request.user,
        action="Inspection completed",
        description=f"User has completed the inspection of the record  {c.idcargaison}",
    )

    return Response(context, status=status.HTTP_200_OK)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def rapportInspection(request):
    id = request.data['id']

    cargaison = Cargaison.objects.get(idcargaison=id)
    inspection = Inspection.objects.get(idcargaison=id)
    if inspection.meterbefore is None:
        inspection.meterbefore = 0
    if inspection.meterafter is None:
        inspection.meterafter = 0
    # seal = InspectionSeal.objects.filter(idcargaison=id) # Not used?
    # if Resultat.objects.filter(idcargaison_id=id).exists():
    #     resultat_data = Resultat.objects.get(idcargaison_id=id)

    govTotal = '{0:.3f}'.format(round(cargaison.gov_total, 3))
    gsvTotal = '{0:.3f}'.format(round(cargaison.gsv_total, 3))
    mtaTotal = '{0:.3f}'.format(round(cargaison.mta_total, 3))
    mtvTotal = '{0:.3f}'.format(round(cargaison.mtv_total, 3))
    # vcfTotal = '{0:.3f}'.format(round(sum(compartiment.values_list('vcf', flat=True)), 3)) # vcf Total is not denormalized yet
    compartiment = Compartiment.objects.filter(idinspection=inspection.idinspection)
    vcfTotal = '{0:.3f}'.format(round(sum(compartiment.values_list('vcf', flat=True)), 3))

    densite = densite15(inspection.temp, inspection.dens)  # densite 15c
    govMeter = round((inspection.meterafter - inspection.meterbefore) / 1000, 3)  # govmeter
    vcfMeter = vcf(densite, inspection.temp)  # vcfMeter
    gsvMeter = gsv(vcfMeter, govMeter)  # gsvMeter
    mtaMeter = mta(gsvMeter, densite)  # mta Meter

    govLt = float(cargaison.volume)  # gov LT
    # vcfLt = vcf(densite, inspection.temp)  # VCF LT # Not used
    gsvLt = (cargaison.volume15)  # GSV LT
    if gsvLt is None:
        gsvLt = 0
    # gsvLt = gsv(vcfLt, govLt)  # GSV LT
    mtvLt = (cargaison.tonnagevide)  # MTV LT
    if mtvLt is None:
        mtvLt = 0
    # mtvLt = mtv(gsvLt, densite)  # MTV LT
    mtaLt = (cargaison.tonnageair)  # MTA LT
    if mtaLt is None:
        mtaLt = 0
    # mtaLt = mta(gsvLt, densite)  # MTA LT

    # Certified Quantity
    if govMeter > 0:
        govMax = govMeter
        gsvMax = gsvMeter
        mtaMax = mtaMeter
    else:
        if float(govTotal) > 0:
            govMax = govTotal
            gsvMax = gsvTotal
            mtaMax = mtaTotal
        else:
            if govLt > 0:
                govMax = govLt
                gsvMax = gsvLt
                mtaMax = mtaLt
            else: # Added a fallback
                govMax = 0
                gsvMax = 0
                mtaMax = 0

    fraisOcc = round((11 * float(gsvMax)), 3)  # Frais occ a Payer

    context = {
        'qrCode':cargaison.qrcode,
        'immatriculation':cargaison.immatriculation,
        'entrance':cargaison.nom_frontiere,
        'dateArrivee':cargaison.dateheurecargaison.date(),
        'origin':cargaison.provenance.name,
        'produit':cargaison.nom_produit,
        'dateInspection':cargaison.date_inspection.date() if cargaison.date_inspection else inspection.dateinspection.date(),
        'fournisseur':cargaison.nom_importateur,
        'entrepot':cargaison.nom_entrepot,
        #Jaugeage
        'govTotal':govTotal,
        'densite':densite,
        'gsvTotal':gsvTotal,
        'mtaTotal':mtaTotal,
        'mtvTotal':mtvTotal,
        'vcfTotal':vcfTotal,
        #LT
        'govLt':govLt,
        'gsvLt':gsvLt,
        'mtvLt':mtvLt,
        'mtaLt':mtaLt,
        #Meter
        'govMeter':govMeter,
        'gsvMeter':gsvMeter,
        #certified Qty
        'govMax':govMax,
        'gsvMax':gsvMax,
        'mtaMax':mtaMax,
        #Frais
        'fraisOcc':fraisOcc,
    }
    return Response(context, status=status.HTTP_200_OK)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def dechargementCargaison(request):
    id = request.data['id']
    meterafter = request.POST['meterafter']
    meterbefore = request.POST['meterbefore']

    # Check if 'meterafter' is a valid number or convert it to 0 if it's None or empty.
    if meterafter is None or not str(meterafter).isnumeric():
        meterafter = 0

    if meterbefore is None or not str(meterbefore).isnumeric():
        meterbefore = 0

    try:
        cargaison = Cargaison.objects.get(idcargaison=id)
        inspection = Inspection.objects.get(idcargaison_id=cargaison)

        inspection.meterafter = meterafter
        inspection.save(update_fields=['meterafter', 'meterbefore'])
        cargaison.etat = 'Cargaison dechargee'
        cargaison.dateDechargement = datetime.datetime.today()
        cargaison.save(update_fields=['etat', 'dateDechargement'])

        context = {
            'id':id
        }

        UserActivityLog.objects.create(
            user=request.user,
            action="Offload of the Truck",
            description=f"User has confirmed the offload of the Truck for the record  {cargaison.idcargaison}",
        )

        return Response(context, status=status.HTTP_200_OK)
    except ObjectDoesNotExist:
        context = {
            'id':id
        }
        return Response(context,status=status.HTTP_400_BAD_REQUEST)

#
# ReceptionLabo

@api_view(['POST'])
@permission_classes([IsAuthenticated])
def receptionEchantillonLabo(request):
    user = request.user
    if user.role_id not in (1, 4):
        return Response({'error': 'Accès refusé.'}, status=status.HTTP_403_FORBIDDEN)
    qr_code = request.data.get('qrCode')
    if not isinstance(qr_code, str) or not qr_code or len(qr_code) > 250:
        return Response({'error': 'Code QR invalide.'}, status=status.HTTP_400_BAD_REQUEST)

    allowed_entrepots = Entrepot.objects.filter(
        ville__affectationville__username_id=user.pk
    ).values('identrepot')
    try:
        with transaction.atomic():
            cargo = Cargaison.objects.filter(
                qrcode=qr_code, entrepot_id__in=allowed_entrepots
            ).select_related('entrepot').select_for_update().first()
            if cargo is None:
                return Response({'error': 'Cargaison introuvable.'}, status=status.HTTP_404_NOT_FOUND)
            if cargo.etat != 'Echantillonner':
                return Response({'error': 'Échantillon déjà traité.'}, status=status.HTTP_409_CONFLICT)
            sample = Entrepot_echantillon.objects.filter(pk=cargo.pk).first()
            if sample is None or LaboReception.objects.filter(pk=cargo.pk).exists():
                return Response({'error': 'Échantillon indisponible.'}, status=status.HTTP_409_CONFLICT)

            Ville.objects.select_for_update().get(pk=cargo.entrepot.ville_id)
            now = timezone.now()
            numcertificatqualite = numCq(cargo.entrepot.ville_id)
            codelabo = codeLabo(cargo.entrepot.ville_id)
            cargo.etat = 'Analyse Labo en cours'
            cargo.save(update_fields=['etat'])
            sample.idcargaison = cargo
            LaboReception.objects.create(
                idcargaison=sample,
                codelabo=codelabo,
                numcertificatqualite=numcertificatqualite,
                datereceptionlabo=now,
            )
    except IntegrityError:
        return Response({'error': 'Échantillon déjà réceptionné.'}, status=status.HTTP_409_CONFLICT)
    return Response({'codeLabo': codelabo}, status=status.HTTP_200_OK)



#Fonction pour les appurement des volumes a Kalemie seulement
@api_view(['POST'])
@permission_classes([IsAuthenticated])
def appurement_vol_api(request):
    # user = request.user.id
    # ville = AffectationVille.objects.get(username_id=user)
    recordId = request.data['id']
    dens = request.data['dens']
    index_deb = request.data['index_deb']
    index_fin = request.data['index_fin']
    temp = request.data['temp']

    if index_deb:
        if index_fin:
            gov = index_fin - index_deb
        else:
            gov = request.data['gov']
    else:
        gov = request.data['gov']

    #Calcul des valeurs GSV, MTV, MTA
    densite = dens
    temperature = temp
    d = densite15(temperature, densite)  # Calcul Dens a 15

    v = vcf(d, temperature)  # VCF
    g = gsv(v, gov)  # GSV
    m = mtv(g, d)  # MTV
    a = mta(g, d)  # MTA

    insp = Inspection(
                dens=densite,
                temp=temperature,
                innagein="cm",
                volumein="Cu.Mtrs",
                tempin="C°",
                weightin="m/t",
                idcargaison_id=recordId
            )
    insp.save()

    insp = Inspection.objects.get(idcargaison_id=recordId)

    seals = SealState.objects.get(idsealstate=1)

    # Process the valid form data (e.g., save it to the database)
    c = Compartiment(
                compart='TANKER',
                sealNumber='N/A',
                gov=g,
                tempcomp=temperature,
                vcf=v,
                mta=a,
                mtv=m,
                gsv=g,
                idinspection=insp,
                sealstate=seals
            )
    c.save()

    #Mise a jour des informations afin de conclure l'inspection
    # c = Cargaison.objects.get(idcargaison=recordId)
    # c.etatInspection = 0
    # c.numact = num_cert_inspection(ville.ville_id)
    # c.save(update_fields=['etatInspection', 'numact'])

    # Example: form.save() or any other data processing logic
    print("Form is valid. Data saved USING API.")

    # Return a JSON response indicating success
    return JsonResponse({"status": "success", "message": "Données enregistrées"})

