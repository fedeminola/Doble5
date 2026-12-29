from django import forms
from .jornada import fecha_jornada
from .models import Venta, ItemVenta, Compra, ItemCompra, Articulo, Proveedor, MovimientoCaja

class VentaForm(forms.ModelForm):
    # La caja no se elige: la vista la determina a partir de esta fecha.
    fecha_venta = forms.DateField(
        label='Fecha de la venta',
        initial=fecha_jornada,
        input_formats=['%Y-%m-%d'],
        widget=forms.DateInput(format='%Y-%m-%d', attrs={'class': 'form-control', 'type': 'date'}),
    )

    class Meta:
        model = Venta
        fields = ['usuario', 'monto_efectivo', 'monto_transferencia']
        widgets = {
            'usuario': forms.HiddenInput(),
            'monto_efectivo': forms.NumberInput(attrs={'class': 'form-control', 'step': '0.01'}),
            'monto_transferencia': forms.NumberInput(attrs={'class': 'form-control', 'step': '0.01'}),
        }

    def clean(self):
        cleaned_data = super().clean()
        for campo in ('monto_efectivo', 'monto_transferencia'):
            if (cleaned_data.get(campo) or 0) < 0:
                self.add_error(campo, "El monto no puede ser negativo.")
        return cleaned_data

class ItemForm(forms.ModelForm):
    """Base de las filas de artículos de ventas y compras."""
    campo_precio = None

    def __init__(self, *args, sede, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['articulo'].queryset = Articulo.objects.filter(sede=sede).order_by('descripcion')

    def has_changed(self):
        # La cantidad viene precargada: una fila sin artículo ni precio (vacía o quitada
        # en pantalla) no cuenta como cargada.
        return any(campo in self.changed_data for campo in ('articulo', self.campo_precio))

    def clean(self):
        cleaned_data = super().clean()
        cantidad = cleaned_data.get('cantidad')
        if cantidad is not None and cantidad < 1:
            self.add_error('cantidad', "La cantidad debe ser al menos 1.")
        precio = cleaned_data.get(self.campo_precio)
        if precio is not None and precio < 0:
            self.add_error(self.campo_precio, "El precio no puede ser negativo.")
        return cleaned_data

class BaseItemFormSet(forms.BaseInlineFormSet):
    """Exige al menos un artículo cargado."""

    def _items(self):
        return [
            form.cleaned_data for form in self.forms
            if form.has_changed() and not self._should_delete_form(form)
        ]

    def clean(self):
        super().clean()
        if not any(self.errors) and not self._items():
            raise forms.ValidationError("Debe cargar al menos un artículo.")

    def total(self):
        campo_precio = self.form.campo_precio
        return sum(item['cantidad'] * item[campo_precio] for item in self._items())

class ItemVentaForm(ItemForm):
    campo_precio = 'precio_venta_momento'

    class Meta:
        model = ItemVenta
        fields = ['articulo', 'cantidad', 'precio_venta_momento']
        widgets = {
            'articulo': forms.Select(attrs={'class': 'form-select articulo-select'}),
            'cantidad': forms.NumberInput(attrs={'class': 'form-control cantidad-input', 'min': '1'}),
            'precio_venta_momento': forms.NumberInput(attrs={'class': 'form-control precio-input', 'step': '0.01'}),
        }

ItemVentaFormSet = forms.inlineformset_factory(
    Venta, ItemVenta, form=ItemVentaForm, formset=BaseItemFormSet,
    extra=1, can_delete=True, can_delete_extra=True
)

class CorreccionStockForm(forms.Form):
    """Un campo opcional por artículo; los que quedan vacíos no se modifican."""

    def __init__(self, *args, articulos, **kwargs):
        super().__init__(*args, **kwargs)
        self.articulos = list(articulos)
        for articulo in self.articulos:
            self.fields[self._field_name(articulo)] = forms.IntegerField(
                label=articulo.descripcion,
                required=False,
                min_value=0,
                max_value=2147483647,
                widget=forms.NumberInput(attrs={
                    'class': 'form-control form-control-sm stock-input',
                    'placeholder': 'Sin cambios',
                    'aria-label': f'Nuevo stock de {articulo.descripcion}',
                }),
            )

    @staticmethod
    def _field_name(articulo):
        return f'stock_{articulo.pk}'

    def filas(self):
        return [(articulo, self[self._field_name(articulo)]) for articulo in self.articulos]

    def cambios(self):
        for articulo in self.articulos:
            stock_nuevo = self.cleaned_data[self._field_name(articulo)]
            if stock_nuevo is not None:
                yield articulo, stock_nuevo

class CompraForm(forms.ModelForm):
    class Meta:
        model = Compra
        fields = ['proveedor', 'usuario', 'gastos_varios', 'bonificaciones']
        widgets = {
            'proveedor': forms.Select(attrs={'class': 'form-select'}),
            'usuario': forms.HiddenInput(),
            'gastos_varios': forms.NumberInput(attrs={'class': 'form-control', 'step': '0.01'}),
            'bonificaciones': forms.NumberInput(attrs={'class': 'form-control', 'step': '0.01'}),
        }

class ItemCompraForm(ItemForm):
    campo_precio = 'precio_costo_momento'

    class Meta:
        model = ItemCompra
        fields = ['articulo', 'cantidad', 'precio_costo_momento']
        widgets = {
            'articulo': forms.Select(attrs={'class': 'form-select articulo-select'}),
            'cantidad': forms.NumberInput(attrs={'class': 'form-control cantidad-input', 'min': '1'}),
            'precio_costo_momento': forms.NumberInput(attrs={'class': 'form-control costo-input', 'step': '0.01'}),
        }

ItemCompraFormSet = forms.inlineformset_factory(
    Compra, ItemCompra, form=ItemCompraForm, formset=BaseItemFormSet,
    extra=1, can_delete=True, can_delete_extra=True
)

class EgresoForm(forms.ModelForm):
    proveedor = forms.ModelChoiceField(
        queryset=Proveedor.objects.all(),
        required=False,
        widget=forms.Select(attrs={'class': 'form-select'})
    )

    class Meta:
        model = MovimientoCaja
        fields = ['monto', 'descripcion', 'metodo_pago', 'proveedor']
        widgets = {
            'monto': forms.NumberInput(attrs={'class': 'form-control', 'step': '0.01'}),
            'descripcion': forms.TextInput(attrs={'class': 'form-control'}),
            'metodo_pago': forms.Select(attrs={'class': 'form-select'}),
        }
